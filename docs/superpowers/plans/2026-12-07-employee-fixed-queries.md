# Fixed Employee Queries in Cards Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A published query for one employee can feed table blocks in that employee's card.

**Architecture:** Keep catalog publication separate from card authorization. At preview, compile a restricted detail query against an approved named projection, prove its fixed employee URI matches the card, and pin the source revision and projection. At read, recompile from the catalog and return only approved typed columns with row and byte caps. Existing aggregate sources continue to work.

**Tech Stack:** Python 3.13, FastAPI, RDFLib, React, TypeScript.

**Spec:** `plans/employee_cards_architecture_and_roadmap.md` and the fixed-employee contract agreed in this conversation.

**Scope:** Activity → Lead → assignedTo → User with `createdAt` and optional `subject` and `title`. Support both a fixed URI in a flat projection and the user's original multi-graph query with surname selection and explicit graph-prefix filters. Reconstruct the query from validated RDFLib algebra, pin its employee, and return approved fields only.

## Tasks

- [x] Failing tests for fixed-employee detail preparation, execution, foreign employee, unsupported SPARQL, and field policy.
- [x] Safe projection compiler and MCP source contract for detail rows.
- [x] Card Turtle compiler allows a source without `employee_id` only for pinned fixed-employee contracts; pin and recheck identity.
- [x] Analytics table rendering accepts typed detail rows while keeping source isolation.
- [x] Document an end-to-end example and run backend and browser suites.

## Verification and decisions

- The user's original GRAPH/OPTIONAL/surname query is a fixture. It runs in an in-memory named-graph Dataset and returns only the pinned employee's records, including empty optional cells. Foreign employees and graph prefixes are excluded.
- Source aliases, Turtle/SPARQL prefixes and triple order do not define the contract. RDFLib algebra establishes the required entity relation and allowed fields.
- Review found projection mismatch between mixed sources, nested SELECT scope loss, OPTIONAL/GRAPH regrouping, and possible inference expansion. Fixed with a common scope fingerprint, explicit rejection of unsupported algebra scopes, `infer=false`, and GraphDB disable-sameAs.
- Fresh full backend run: 148 tests passed. Browser component suite: 16 tests passed, including plain-text rendering of markup in a table cell. Frontend build, Compose configuration and git diff whitespace check passed.
- Real GraphDB and the user's .env were not modified. Runtime data access still requires the approved policy and pinned view projection.
