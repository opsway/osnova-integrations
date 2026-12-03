"""Google Workspace ingest (Gmail and Calendar) for the OpsWay context graph.

Three invariants this package exists to hold:

  * No service account key exists. Mailbox access is minted per-request via
    IAM Credentials signJwt, so every access is an auditable IAM event and
    there is no long-lived credential to steal.
  * No write-capable scope is ever requested. Nothing here can alter, send or
    delete mail, or create, edit or answer a calendar event, however broad the
    read grant is.
  * Scope is an allowlist. Access is granted domain-wide by delegation, so this
    application is the only boundary — and it fails closed.


"""

__version__ = "0.1.0"
