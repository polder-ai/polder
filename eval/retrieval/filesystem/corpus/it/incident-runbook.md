# Incident runbook

How Kestrelbrook Software handles production incidents in Rotawick. Owner: the security officer
and the engineering leads.

## First steps when an incident starts

The person who notices the problem opens an incident channel named inc- followed by the date and a
short subject, and pages the on-call engineer. The on-call engineer becomes incident lead until
someone else takes over explicitly. Write down the time the problem started and what customers
see. Do not fix anything before the lead knows about it: two people changing production at the
same time make an incident longer, not shorter.

## Severity levels

- SEV1: Rotawick is down or data is at risk for many customers. Acknowledge within 10 minutes.
- SEV2: an important function is broken for many customers, or Rotawick is down for one large
  customer. Acknowledge within 30 minutes.
- SEV3: a function is broken with a workaround. Handle within one working day.

The incident lead sets the level and changes it when the picture changes. When in doubt, choose
the higher level: lowering it later costs nothing.

## Roles

The incident lead decides and keeps the timeline. The communications lead writes the updates for
the status page and for account managers, every 30 minutes for SEV1 and every hour for SEV2. The
subject experts investigate and change production only after the lead agrees. For a SEV1 that
lasts longer than one hour, the head of engineering joins the channel.

## Communication with customers

Customers see the status page first. Post the first message within 20 minutes of a SEV1, even if
it only says that the team is investigating. Never name a cause before it is confirmed, and never
name a customer on the status page. Account managers inform their large customers by phone.

## Rolling back

When a release caused the incident, roll back first and investigate afterwards. The rollback
procedure is in the release process; it takes about ten minutes. Database migrations that cannot
be rolled back need the release manager before any further step.

## Closing an incident

The lead closes the incident when customers no longer see the problem for 30 minutes. Write the
final status page message and archive the channel. Keep the timeline: it is the input of the
review.

## After the incident

A post-incident review is held within 5 working days for every SEV1 and SEV2. The incident lead
schedules it and invites everyone who took part. The review looks for causes in the system and
the process, never for someone to blame. Every action item gets an owner and a date, and the
security officer checks the open items every month.
