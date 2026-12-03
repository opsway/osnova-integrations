# Repo guide

**osnova-integrations** — readers, syncs and the connector that feed OSNOVA's
Mind (`readers/`, `sync/`, `connectors/`). [README.md](README.md) has the path
into Mind and what each directory is; each package's README has the rest.

## Working rules

**Start from the systems, not from the docs.** Before working on something, read
its current state from where it lives — `gcloud`, the source system, Mind.

**A topic has one publisher and push-only consumers.** A new consumer of a
stream is a new push subscription to a service we run, never a pull
subscription; `readers/google/deploy/60_test_pubsub.sh` and
`sync/jira/deploy/99_verify.sh` fail on one.

**No deployment's values in the code.** Projects, hosts, domains, mailbox lists and
client lists come from the settings folder (README, "Deploying"); code and
`settings.example/` carry example values only.
