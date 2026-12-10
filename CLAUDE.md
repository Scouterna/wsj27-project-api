# wsj27-project-api

## Git workflow

The branch model, release steps and recipes are shared with wsj27-auth-api and live in
the parent `../CLAUDE.md` ("Git workflow for wsj27-project-api and wsj27-auth-api"),
which Claude Code loads automatically. Work is tracked on the shared WSJ27 GitHub
project; how agents use it is in the `github-project` memory, imported by the same file.

What is specific to this repo:

- **When a branch goes into `dev`:** once Campfire work that uses it is in progress, so
  Joakim can build against the real API, demonstrations run in dev, and the API docs
  there are live. Or when Håkan asks. A branch that no Campfire work uses never goes to
  `dev`; it is released from its branch and tried in staging.
- **Behaviour changes** (a renamed role, a response shape, a removed field) are named in
  the issue's notes and told to Joakim before the merge into `dev`.
- The case API is the example of several issues sharing one branch.
