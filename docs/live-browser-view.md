# Live browser view

The MVP engine attaches a Chrome DevTools Protocol screencast to the active
Playwright page. Frames are sent to connected viewers in memory and are not
saved as run artifacts. The live WebSocket accepts only the configured
AIService bearer token; BlindSpotBE is the only intended caller.

Each frame may carry a `cursor` object naming the control the action loop is
about to touch: `x`/`y` normalized to `0..1` against the session viewport, a
`phase` of `aiming` or `acting`, the action, and a redacted label. The hub
retains the latest cursor per run and stamps it onto the next frame, because a
standalone message would be evictable by frame pressure. The key is absent when
nothing has been measured, which means draw nothing — never the last position.
Coordinates are live-only: they are not recorded on `blindspot.actions` and do
not appear in replay. Credential entry happens on a different code path from
the action loop, so no cursor is published while logging in.

AIService's Cloud Run service must have session affinity enabled so a viewer
connection using the cookie from job intake reaches the instance running that
job. The run page is view-only and the screencast stops when the run ends.
