# TWS market data bridge

Cloud selects `MARKET_DATA_PROVIDER=TWS`; UW remains a reversible alternative.
`TWS_BRIDGE_TOKEN` must be a random secret of at least 32 characters.
The Mac's private JSON config contains the same `token`, HTTPS `url`, local
TWS `port` (7496), and a distinct `client_id` (179).
Run `python bridge/tws_worker.py --config /private/path/config.json` using
an environment with ibapi and httpx. The config must have mode 0600.
The worker only requests contract details, quotes and historical index bars.
It never calls order methods. Keep TWS logged in, API enabled and the Mac awake.

The relay is outbound HTTPS: do not expose TWS or its socket port publicly.
This deployment assumes one Railway service replica. A rolling restart may
briefly drop pending data requests; consumers fail closed and retry normally.

SPX and existing company tracking use live Bid/Ask. Frozen/delayed quotes,
quotes older than 10 seconds, crossed markets and unavailable quotes are rejected.
Sizes do not refresh price timestamps. The bridge health is connection health,
not a guarantee of a fresh quote for every contract.

SPX contract discovery samples a bounded chain near the index (60 on requested
side). Outside index hours a historical index close may centre discovery, but
is never used as an executable price. Selection still uses fresh option quotes.
Existing selection thresholds and protection rules are unchanged.

Hourly SPX radar uses cumulative-volume differences over continuously observed
contracts and a midpoint-based estimated value. Initial volume, reconnect gaps,
resets and gaps longer than 60 seconds are excluded. Coverage is partial and
explicitly labelled. It is not directional premium flow, a sweep detector or a
complete market tape. An initial warm-up can yield no report. Existing hourly
approval, public posting consent and /RS stop behavior are retained.

UW-specific watch, unusual-flow scanners, flow selection, and contract-support
checks are suspended in TWS mode. Company TradingView filter alerts stay isolated
in their existing private route; this release does not change them into automatic
company contract entries. Existing company positions continue their tracking.

Rollback: change MARKET_DATA_PROVIDER back to UW and redeploy (requires active
UW subscription). Do not rollback to an expired provider as an outage workaround.
