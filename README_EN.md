# OpenQMS

OpenQMS is a modular quality management platform for manufacturers. It supports IATF 16949 quality workflows across FMEA, control plans, incoming inspection, statistical process control, and 8D corrective action.

**[Try the live demo](https://qms.smartindustry.world/?utm_source=github&utm_medium=readme_en&utm_campaign=openqms_demo)** · **[中文文档 →](README.md)**

## How business modules work with AI agents

In the opt-in 8D agent pilot, an employee can select an approved model deployment to propose D5 corrective actions based on a verified D4 root cause and its linked FMEA evidence. Proposals remain pending until an authorized employee reviews the evidence, confirms the wording, and adopts the measure in CAPA. [8D agent pilot and model configuration](docs/development/r5-model-egress.md)

- **Shared business records.** The architecture gives plugins access to context through module interfaces that retain the report, source references, and versions. Employees and agents work from the same quality records, so a reviewer can trace a proposal back to its evidence.
- **Task-scoped capabilities.** Each module declares the context it can share and the business commands it supports. An agent can request more information over several rounds and choose its next step. The platform checks the acting identity, plugin grants, and task scope on each call. The business module handles state transitions, approvals, and auditing.

8D is the first integration. Other modules will define their own data access and commands as they adopt the architecture. [Current architecture](docs/architecture.md) · [Modular QMS and AI plugin design](docs/superpowers/specs/2026-09-22-modular-qms-agent-architecture-design.md)

---

## Feature Overview

| Module | Description |
|--------|-------------|
| **FMEA** | AIAG-VDA 7-step PFMEA/DFMEA, graph model editing, 7-step generation wizard, automatic RPN/AP calculation, approval workflow |
| **8D / CAPA** | D1–D8 step progression, team formation, FMEA linking, approval closure |
| **Control Plan** | One-click generation from PFMEA, bidirectional sync, version management |
| **Special Characteristics** | CC/SC identification, coverage matrix, FMEA→CP linkage, traceability view |
| **SPC** | X̄-R / I-MR / P/NP/C/U control charts, 8 out-of-control rules, Cp/Cpk calculation |
| **MSA** | GR&R, bias, linearity, stability, attribute Kappa analysis |
| **IQC** | AQL sampling plans, inspection lot management, AQL optimization configuration |
| **Supplier Management** | Supplier profiles, performance evaluation, supplier risk configuration |
| **SCAR** | Supplier Corrective Action Request, 5-state lifecycle |
| **Customer Complaint / RMA** | Customer complaint intake, RMA returns, CAPA/FMEA linkage |
| **APQP** | Five-phase gate management, Gantt chart, deliverable checklists |
| **PPAP** | AIAG 18 elements, 5-state lifecycle, Level 1–5 required-field mapping |
| **Management Review** | ISO 9001 §9.3 data package auto-summary, action tracking closure |
| **Internal Audit** | System/process/product audits, checklists, finding tracking |
| **Customer Audit** | Audit scheduling, finding tracking, corrective closure |
| **Quality Objectives** | Three-level objective tree, approval workflow, dashboard KPI |
| **ERP / MES / PLM** | External system integration dashboards and data sync |
| **Knowledge Graph** | FMEA/CP knowledge association and visualization |
| **Group Management** | Multi-plant dashboards, plant comparison, group-level suppliers and audits |
| **Product Type Master Data** | Shared cross-factory product classification, product-line attribution and semantic-search filtering |

---

## Tech Stack

| Layer | Technology |
|-------|------------|
| Backend | Python 3.11 / FastAPI 0.115 (async) / SQLAlchemy 2.0 (async) / PostgreSQL 15 / Redis 7 (optional for development) |
| Frontend | React 18 / TypeScript 5.6 / Vite 5.4 / Ant Design 5.21 |
| Infrastructure | Docker Compose / Alembic (migrations) / Neo4j 5 (knowledge graph) / Ollama (AI recommendations) |

---

## Quick Start

### Prerequisites

- [Docker](https://www.docker.com/get-started) with Docker Compose
- 4 GB+ available memory (Neo4j + Ollama each use 256–512 MB)

New development stacks need Python 3 to generate credentials. For existing volumes see the [upgrade notes](docs/en/deployment.md).

### 1. Start Services

```bash
git clone https://github.com/Open-Industry-System/OpenQMS.git
cd OpenQMS
export DEMO_ACCOUNT_MODE=public  # isolated demo only
python3 scripts/init-dev-env.py  # fresh checkout only
docker compose up -d db neo4j
```

Wait for all containers to become healthy (about 30 seconds):

```bash
docker compose ps   # Confirm db/neo4j are healthy
```

### 2. Initialize the Database

```bash
docker compose run --rm backend alembic upgrade head
```

### 3. Import Demo Data

```bash
docker compose run --rm backend python -m app.seed
```

Output `Seed data created successfully!` indicates success.

After applying migrations and importing the demo data, start the complete application stack:

```bash
docker compose up -d
```

Development and E2E skip Redis by default. For Agent short-term memory tests, run `docker compose up -d --wait redis`.

### 4. Access the System

| Page | URL | Description |
|------|-----|-------------|
| Public project home | [http://localhost:5173/](http://localhost:5173/) | No login required |
| System login | [http://localhost:5173/login](http://localhost:5173/login) | Login entry |
| Dashboard | [http://localhost:5173/dashboard](http://localhost:5173/dashboard) | Available after login |

The following seed accounts are for local development only:

| Username | Password | Role | Description |
|----------|----------|------|-------------|
| `admin` | `Admin@2026` | System Administrator | Full permissions, can manage users and permissions |
| `engineer` | `Engineer@2026` | Quality Engineer | FMEA/SPC/MSA editing, CAPA editing |
| `manager` | `Manager@2026` | Quality Manager | Approval permissions, can close CAPA |
| `viewer` | `Viewer@2026` | Read-only User | Read-only access to all modules |
| `groupadmin` | `GroupAdmin@2026` | System Administrator (Group) | Multi-plant management permissions |

> Public deployments must not expose these seed credentials. The Viewer demo entry remains hidden until a dedicated demo account is explicitly configured.

### 5. API Documentation

- Swagger UI: **http://localhost:8000/docs**
- ReDoc: **http://localhost:8000/redoc**

---

## Module Support Status

| Status | Description |
|--------|-------------|
| ✅ Complete | Full front-end and back-end functionality, including demo data |
| 🔧 In Development | Backend API ready, partial front-end functionality implemented |
| 📋 Planned | Design documentation only, not yet developed |

| Module | Status | Description |
|--------|:------:|-------------|
| FMEA | ✅ | PFMEA/DFMEA editor, 7-step generation wizard, approval workflow |
| 8D / CAPA | ✅ | D1–D8 step progression, FMEA linking |
| Control Plan | ✅ | One-click generation from PFMEA, version management |
| Special Characteristics | ✅ | CC/SC identification, coverage matrix, traceability |
| SPC | ✅ | Control charts + out-of-control rules + process capability |
| MSA | ✅ | GR&R / bias / linearity / stability / Kappa |
| IQC | ✅ | AQL sampling, inspection lots, AQL optimization |
| Supplier | ✅ | Profiles + performance + risk configuration |
| SCAR | ✅ | 5-state lifecycle |
| Customer Complaint / RMA | ✅ | Complaints + returns + CAPA linkage |
| APQP | ✅ | Five-phase gates + Gantt chart |
| PPAP | ✅ | 18 elements, Level 1–5 |
| Management Review | ✅ | Data package summary + action tracking |
| Internal Audit | ✅ | Three audit types + findings |
| Customer Audit | ✅ | Audit scheduling + corrective closure |
| Quality Objectives | ✅ | Three-level objective tree + KPI |
| Supplier Risk | ✅ | Risk rule configuration + risk dashboard |
| Supply Chain Risk Map | ✅ | Multi-dimensional risk heatmap |
| Group Management | ✅ | Multi-plant dashboard + comparison + group suppliers |
| Product Type Master Data | ✅ | Cross-factory product-line classification + semantic-search filtering |
| ERP Integration | ✅ | Dashboard + connection configuration + data sync |
| MES Integration | ✅ | Dashboard + connection configuration + production/scrap data |
| PLM Integration | ✅ | Parts/BOM/change orders + mock connector |
| Knowledge Graph | ✅ | Neo4j visualization + FMEA/CP association |
| Change Impact | ✅ | Impact analysis + risk scoring |

---

## Documentation Directory

| Document | Description |
|----------|-------------|
| [Deployment Guide](docs/en/deployment.md) | Docker / local development environment setup |
| [Architecture Overview](docs/en/architecture.md) | Front-end and back-end architecture, permission model, data flow |
| [User Guide](docs/en/user-guide.md) | Login, navigation, common operations |
| [Admin Guide](docs/en/admin-guide.md) | User management, permission configuration, plant assignment |
| [Permissions Reference](docs/en/permissions.md) | Full permission matrix |
| [Development Guide](docs/en/development.md) | Development conventions, adding new modules |
| [Roadmap](docs/ROADMAP.md) | Development plan and progress |
| [Decision Log](docs/DECISIONS.md) | Key architecture decisions (ADRs) with context and consequences |

### Module Manuals

| Manual | Modules Covered |
|--------|----------------|
| [Planning & FMEA](docs/en/modules/planning.md) | FMEA, Control Plan, APQP, PPAP, Special Characteristics |
| [CAPA / 8D](docs/en/modules/capa.md) | 8D step progression, approval workflow |
| [IQC & Suppliers](docs/en/modules/iqc-supplier.md) | Incoming inspection, supplier management, supplier risk, supply chain risk map |
| [SPC & MSA](docs/en/modules/spc-msa.md) | Statistical Process Control, Measurement System Analysis |
| [Customer Quality](docs/en/modules/customer-quality.md) | Customer complaints, RMA, customer audits, SCAR |
| [Management Review & Quality Objectives](docs/en/modules/management-review.md) | Management review, quality objectives, dashboards |
| [ERP / MES / PLM](docs/en/modules/erp-mes-plm.md) | External system integration |
| [Knowledge Graph & Change Impact](docs/en/modules/knowledge-graph.md) | Knowledge graph visualization, change impact analysis |
| [Group Management](docs/en/modules/group.md) | Multi-plant, group suppliers, group audits |

---

## License

OpenQMS uses the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE). This source-available license allows use, modification, distribution, and commercial use by everyone except Anthropic and the other parties defined in Section 2. Redistributors must retain the copyright notice, permission notice, and Section 2. Derivative works remain subject to Section 2.

Independent users may choose their own tools, including Claude Code, for their own purposes. This gives Anthropic no right to retain the work or use it for training or evaluation. Versions previously released under MIT remain under MIT.
