# Review context

For the pre-push reviewer. How this API is used, so likelihood ratings fit real use.
General rules are in CLAUDE.md and README.md.

## Who uses it and how much

- People: the troop leaders and CMT (contingent management team) of the Swedish
  contingent to World Scout Jamboree 2027 in Poland, through the Campfire app.
  About 213 leaders in 53 troops and 59 CMT members, some 270 people in all. The
  other ~2,300 contingent members (youth and IST) get no roles and no access.
- Services: wsj27-auth-api reads `GET /participants/roles` about once an hour, and a
  Discord bot reads it too.
- Any CMT member may create and edit polls. Leaders and CMT open cases. Two people
  editing the same poll or case at the same moment is rare.
- Load is small. There are no load figures yet; the busiest time will be the
  jamboree itself, summer 2027.

## Polls

- Polls are meant to run hours to days. The code accepts shorter ones, but timing
  gaps of up to a minute, set by the 60 s message loop, are acceptable.
- A troop has 4 leaders (one has 5). Two leaders answering the same troop poll at
  the same moment is rare; the last answer wins by design.

## Cases

- Pictures attached to notes are mostly phone photos. Screenshots and drawings,
  and pictures with transparency, are uncommon.

## Deployment

- Kubernetes, one API pod per environment. A rolling update briefly runs the old
  and the new pod side by side, which is why the poll loop claims each message in
  the database.
- Scoutnet data (participants and their roles) is cached in memory and refreshed
  every hour, so it can be up to an hour old.
- PostgreSQL. The app only creates tables (`CREATE TABLE IF NOT EXISTS`) and never
  alters them; a change to an existing table is applied by hand in each database.
  Value rules live in code, not in DB CHECK constraints. Without `POSTGRES_DSN`,
  `/cases` and `/polls` are left out.

## Deliberate decisions (not findings)

- Poll messages are claimed before they are sent: at most once, so a crash between
  claim and send can drop one. Delivery is a logging-only stub for now.
- Last-seen times are kept in memory and written every 5 minutes; a crash loses at
  most 5 minutes of them.
- Races between two requests in the same second are accepted where the worst
  outcome is small and needs no repair: a last write winning over another, an
  eleventh picture on a note when two uploads cross the limit, or a write that
  passed its access or open-case check just before access was removed or the case
  closed. Report a race only if it can corrupt data, leak data, or happen often.
- A note the caller may not read still moves its case's `latest_note_at`. Users
  know that they don't always see every note.
- Note pictures are sent with `Cache-Control: private, max-age=31536000, immutable`.
  A stored picture never changes, and someone who later loses access has already
  seen it.
- Tests run against a fake database; there are no Postgres-backed tests. Report a
  case where the fake hides a real difference in the changed code, not the general
  absence of Postgres tests.
