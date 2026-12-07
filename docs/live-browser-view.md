# Live browser view

The MVP engine attaches a Chrome DevTools Protocol screencast to the active
Playwright page. Frames are sent to connected viewers in memory and are not
saved as run artifacts. The live WebSocket accepts only the configured
AIService bearer token; BlindSpotBE is the only intended caller.

Each frame carries a `cursor` object naming the control the action loop is
about to touch: `x`/`y` normalized to `0..1` against the session viewport, a
`phase` of `aiming`, `acting` or `idle`, the action, and a redacted label. The
hub retains the latest cursor per run and stamps it onto the next frame,
because a standalone message would be evictable by frame pressure.

The pointer is on screen for every frame of a run. Attaching seeds
`RESTING_CURSOR` — phase `idle`, a little right of centre — so the overlay is
never blank before the first action; it used to be, for the whole opening of a
run, which reads as a broken view rather than a waiting one. Between steps the
pointer stays at the last position actually measured and only its phase drops
to `idle`; the planning round-trip is far longer than the action itself, so
clearing it there made the pointer flicker in and vanish. Detaching drops the
cursor with the page it was measured against, and the next attach seeds the
resting position again.

The resting position is the one coordinate in this payload that is chosen
rather than measured. A page's virtual mouse really is at the origin until a
step moves it, but a pointer in the extreme corner was not visible enough to
be worth that literalism. Phase is what disambiguates: `aiming` and `acting`
are always measured control centres, `idle` is either a real last-measured
position or the resting seed, and neither is a claim about a target.
Coordinates are live-only: they are not recorded on `blindspot.actions` and do
not appear in replay. Credential entry happens on a different code path from
the action loop, so no cursor is published while logging in.

AIService's Cloud Run service must have session affinity enabled so a viewer
connection using the cookie from job intake reaches the instance running that
job. The run page is view-only and the screencast stops when the run ends.
