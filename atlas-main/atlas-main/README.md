# atlas-main (IP Atlas front end)

Vite + React + TypeScript single-page app for IP Atlas. Cognito login, WebSocket chat, Plotly
dashboards. Deployed to Amplify app `protege-frontend` by the GitHub Actions workflow in
`.github/workflows/deploy.yml` on every push to `main` (self-hosted Windows runner, OIDC role).

## Two chat modes (sidebar switch)

| Mode | Backend | Use |
|---|---|---|
| **Quick chat** | `sendmessage` route → Protégé single-agent worker (`worker-ipl`) | Fast questions: rankings, entity profiles, ad-hoc searches, charts |
| **Atlas workflow** | `atlaschat` route → SQS → `atlas-agent-ipl` (Main Agent + 7 Sub Agents) | Full landscape cases: scope → search design → screening → reading → analysis, with approval gates R3/R5/R7/R9/R11 |

Atlas cases are listed from atlas-api with their stage badge (`atlascases`), history is replayed
over the socket (`atlashistory`), and every approval answer is an ordinary message. A long stage
shows progress steps (which Sub Agent is running) until the Main Agent's reply arrives; turns can
take up to 15 minutes.

## Build

```
npm ci
npm run build          # needs VITE_COGNITO_CLIENT_ID, VITE_COGNITO_POOL_ID, VITE_HISTORY_API_BASE, VITE_WS_URL
```

The four `VITE_*` values are the same as the Amplify app's environment variables; the workflow
reads them from repository variables.

## Files touched for the Atlas workflow

- `src/pages/ChatPage.tsx`: `ChatKind` (`protege` | `atlas`), mode switch, case list with stage,
  `atlaschat` / `atlascases` / `atlashistory` messages, Atlas suggestions and copy.
