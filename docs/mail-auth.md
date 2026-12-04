# Mail authentication (SPF / DKIM / DMARC)

Status as of Dec 4, 2026 (Launch Readiness Gate item): **no agent
sends email today**, so there is no sending domain to align yet.
Verified firsthand on Dec 4, 2026: a codebase sweep found no SMTP
or mail-sending code (the only hits were false positives). Lead
follow-up happens by phone from the staff queue; the sales agent
never emails prospects.

## Before any agent sends mail

The day an agent starts sending email on a custom domain (for
example lead notifications or follow-ups from a studio domain),
publish all three records for that domain **before** the first
send, using the sending provider's exact values:

1. **SPF** — a TXT record on the domain authorizing only the
   provider's servers (`v=spf1 include:<provider> -all`).
2. **DKIM** — the provider's selector TXT/CNAME records, with
   signing enabled in the provider for that domain.
3. **DMARC** — a TXT record at `_dmarc.<domain>` starting at
   `p=none` with a `rua` reporting mailbox; tighten to
   `p=quarantine`, then `p=reject`, once reports show only
   legitimate senders.

The concrete record values depend on the sending service chosen
with the custom-domain decision (see deploy/CHECKLIST.md, Launch
Readiness Gate section). Sending without all three aligned
records risks spam-folder delivery and domain spoofing; the
deploy must not enable a mail-sending feature until the records
verify (provider dashboard green + a test message passing
SPF/DKIM/DMARC alignment).
