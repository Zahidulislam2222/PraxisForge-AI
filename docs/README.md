# Engineering documentation

This documentation describes release 14 as of 7 December 2026. All ten build phases are delivered, with one open item: scheduled backups. Live capabilities and planned work are labelled separately throughout. A target is never presented as a result. Repository-relative paths describe public source; production topology, recovery material and private execution evidence stay outside public artifacts.

| Guide                                                 | Purpose                                                            |
| ----------------------------------------------------- | ------------------------------------------------------------------ |
| [Overview for clients and developers](overview.md)    | What it does, what is live, trust, scale and how to adopt it       |
| [Architecture](architecture.md)                       | State ownership, workflow, trust boundaries and data flow          |
| [Configuration and setup](configuration.md)           | Typed settings, prerequisites and installation                     |
| [API reference](api.md)                               | Implemented endpoints, authentication and action semantics         |
| [Integrations](integrations.md)                       | Connectors, scopes, who connects, and what is not offered          |
| [Deployment](deployment.md)                           | Immutable releases, provenance and rollback                        |
| [Operations](operations.md)                           | Checks, stuck tasks, incidents, key rotation, assistant operations |
| [Engineering lab](lab.md)                             | Local isolated stack: setup, accounts, restore and local rollback  |
| [Security and threat model](security-threat-model.md) | Assets, surfaces, controls and residual risks                      |
| [Privacy and legal](privacy-legal.md)                 | Actual data handling, US/EU applicability and responsibilities     |
| [Evaluation](evaluation.md)                           | Recorded gates, real workflow evidence and future quality testing  |
| [Disaster recovery](disaster-recovery.md)             | Encrypted snapshots, isolated restore and host-loss work           |
| [Scalability and SLO](scalability-slo.md)             | Measured load and recovery, 99% objective, staged path to 1M+      |
| [Roadmap](roadmap.md)                                 | Ten delivered phases, next work in order, growth stages            |
| [Case study](case-study.md)                           | The problem, design, release method, measured results and lessons  |

Clients: start with the overview. Developers: start with architecture, then setup. Before accepting sensitive business data, assess the threat model, privacy responsibilities and recovery limitations for the intended deployment. A successful bounded release does not establish suitability for regulated decisions, untrusted tenant execution or large-scale admission.

Repository policies: [security reporting](../SECURITY.md), [contributing](../CONTRIBUTING.md), [release history](../CHANGELOG.md), [third-party notices](../THIRD_PARTY_NOTICES.md).
