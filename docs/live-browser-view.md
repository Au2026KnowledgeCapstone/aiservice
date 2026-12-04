# Live browser view

The MVP engine attaches a Chrome DevTools Protocol screencast to the active
Playwright page. Frames are sent to connected viewers in memory and are not
saved as run artifacts. The live WebSocket accepts only the configured
AIService bearer token; BlindSpotBE is the only intended caller.

AIService's Cloud Run service must have session affinity enabled so a viewer
connection using the cookie from job intake reaches the instance running that
job. The run page is view-only and the screencast stops when the run ends.
