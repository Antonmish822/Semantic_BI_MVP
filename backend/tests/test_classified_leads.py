import json
import unittest
from datetime import datetime, timedelta, timezone

from rdflib import Graph, URIRef

from services.analytics.classified_deals import EXPLICIT_DATASET
from services.analytics.deal_classification import B24, compile_lead_classification, compile_deal_classification
from services.analytics.domain import RDFStoreClient
from tests.test_classified_deals import FixtureStore


NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
LEAD = URIRef("urn:crm-pulse:dashboard-class:WebsiteLead")
DEAL = URIRef("urn:crm-pulse:dashboard-class:WonDeal")
CLASSES = f"""
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix b24: <https://example.org/bitrix24#> .
<{LEAD}> a owl:Class ; rdfs:label "Лиды с сайта"@ru ;
  owl:equivalentClass [ owl:intersectionOf (b24:Lead
    [ a owl:Restriction ; owl:onProperty b24:sourceCode ; owl:hasValue "WEB" ]) ] .
<{DEAL}> a owl:Class ; rdfs:label "Успешные сделки"@ru ;
  owl:equivalentClass [ owl:intersectionOf (b24:Deal
    [ a owl:Restriction ; owl:onProperty b24:stageSemantic ; owl:hasValue "S" ]) ] .
"""


class LeadStore(FixtureStore, RDFStoreClient):
    def select(self, query, *, explicit_only=False):
        assert explicit_only == (EXPLICIT_DATASET in query)
        rows = self.dataset.query(query.replace(EXPLICIT_DATASET, ""))
        return json.loads(rows.serialize(format="json"))["results"]["bindings"]


class ClassifiedLeadsChecks(unittest.TestCase):
    def test_lead_class_filters_every_block_while_conversion_class_only_filters_target_deals(self):
        graph = Graph().parse(data=CLASSES, format="turtle")
        lead_class = compile_lead_classification(graph, LEAD)
        conversion_class = compile_deal_classification(graph, DEAL)
        store = LeadStore()
        leads = {}
        for index, source in enumerate(("WEB", "WEB", "PHONE", "WEB", "WEB", "WEB"), 1):
            lead = leads[index] = URIRef(f"urn:test:lead:{index}")
            created = NOW - (timedelta(hours=1) if index == 5 else timedelta(days=index))
            store.add("lead", lead, {B24.createdAt: created, B24.sourceCode: source,
                                    B24.statusCode: "CONVERTED" if index == 6 else "NEW"})
        store.add("lead", leads[3], {B24.sourceCode: "WEB", B24.createdAt: NOW - timedelta(days=3)},
                  graph_prefix=store.graph_prefix + "foreign:")
        store.add("activity", URIRef("urn:test:activity:one"),
                  {B24.owner: leads[1], B24.ownerTypeId: "1", B24.createdAt: NOW - timedelta(hours=23)})
        for index, stage in ((1, "S"), (2, "P"), (3, "S")):
            store.add("deal", URIRef(f"urn:test:deal:{index}"),
                      {B24.originLead: leads[index], B24.stageSemantic: stage, B24.categoryCode: "1",
                       B24.createdAt: NOW - timedelta(days=index, hours=-3)})

        pulse = store.lead_pulse(now=NOW, lead_class=lead_class)
        self.assertEqual(pulse["summary"]["created_30d"], 5)
        self.assertEqual(pulse["summary"]["sla_eligible_count"], 4)
        self.assertEqual(pulse["summary"]["sla_within_2h_count"], 1)
        self.assertEqual(pulse["response_trend"][-1]["sla_eligible_count"], 4)
        self.assertEqual([row["uri"] for row in pulse["red_leads"]], [str(leads[4])])

        standard = store.lead_conversion_trend(now=NOW)["conversion_trend"][-1]
        self.assertEqual(standard["sample_size"], 1)
        custom = store.lead_conversion_trend("1", now=NOW, lead_class=lead_class,
                                             conversion_class=conversion_class)["conversion_trend"][-1]
        self.assertEqual(custom["sample_size"], 1)
        self.assertEqual(custom["average_conversion_minutes"], 180)
        no_match = store.lead_conversion_trend("2", now=NOW, lead_class=lead_class,
                                               conversion_class=conversion_class)["conversion_trend"][-1]
        self.assertEqual(no_match["sample_size"], 0)

    def test_class_rejects_wrong_entity_and_unsupported_field(self):
        graph = Graph().parse(data=CLASSES, format="turtle")
        with self.assertRaises(ValueError):
            compile_lead_classification(graph, DEAL)
        for invalid in ("b24:assignedTo", "b24:title"):
            graph = Graph().parse(data=CLASSES.replace("b24:sourceCode", invalid), format="turtle")
            with self.assertRaises(ValueError):
                compile_lead_classification(graph, LEAD)
