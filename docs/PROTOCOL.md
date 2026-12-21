# BTD6AI trainer contract · v1

Server base **http://<Tailscale IP>:8765/api/v1**. All paths below are relative. Run locally against 127.0.0.1 first. JSON is UTF-8. UTC timestamps are ISO 8601. All UUIDs are canonical lowercase strings. Only GET /health is public. Send Authorization: Bearer <trainer token> on every other request. The trainer may generate its own persistent token and UUID, subject to host approval; the host may also issue tokens. Never send credentials in URLs.

## Cursor client (btd6ai/dist)

The service accepts the working trainer's own protocol in addition to the minimal example below. Use DistSession with the root URL, a persistent device UUID and its self-generated token. The first register places a request on the host for approval. Restart that client once approved. The trainer must never send its identity file to Git or send its key to a public endpoint.

- Use display_name, trainer_token (also as Bearer) and protocol_version "1" at registration. Registration returns device_id, trainer_id and display_name. A first-time request is HTTP 403 pending host approval; a UUID/token mismatch is 409 and revoked credentials are 401. Connect returns trainer_id, session_id, hero, mode, map_id and map_revision. Supply session_id and device_id in JSON on subsequent calls. For this transport only, the current session of that approved device authorizes binary uploads and GETs. The WebSocket first frame is a hello with device_id, session_id and trainer_token. An invalid or missing hello closes it.
- The maps inventory form returns upload, models, geometry, knowledge and already_stored arrays. already_stored receipts include map_id, game_id, sha256 and review_state; matching stored packets are not requested again. Each sync pins the active map's latest knowledge to the selected model. Download geometry and recompute the trainer's fingerprint before game start. The 32 flat positions are returned as slots with i, u and v. The model's weights are trainer-compatible NPZ. Geometry includes the calibrated field, reference_screen and nested scan and canonical fields. Model and knowledge must be applied together at the next game boundary.
- Use X-Sha256, X-Map-Id, X-Game-Id and X-Fingerprint from the archived game for uploads. The fingerprint in the checksum-verified metadata is authoritative; the X-Fingerprint header is currently advisory to tolerate older clients. btd6ai.gamezip.v1 has nested member hashes and sizes, action index i, a towers.events list and last_round / summary.ret in result. Hash the finished ZIP. Hold the pending archive until stored=true (durable=true is also returned), sha256 and game_id match. Older models are accepted only with known provenance. Raw legacy imports stay separate until verified. Do not upload model.npz.
- replace_changed_keys deltas are rebased against the submitted model's published knowledge. The server updates selected strategy fields, derives counters independently, ignores device-specific keys and never applies global deletes. Rebasing several smoothed updates or saturated counts is approximate. Send independent observations when possible. Load the server's knowledge before taking the per-game before snapshot, including after reconnection.
- Commands include id, device_id, params, expires_at in UTC ISO 8601 format and a flat action. The same command can arrive via pending_commands on heartbeat or WebSocket. Apply it once. Return result and reason on the ack endpoint. Keep the local kill latch authoritative.

## Join and refresh (minimal client)

1. POST /trainers/register with {"device_id":"<persistent UUID>","trainer_name":"Cameron","protocol_version":1}. A token binds on first use. Repeat on full sync. POST /trainers/connect with the same fields and optional connection_date, client_version, resolution, map_id and inventory summary. Both respond with trainer_id (= device_id), server_time, protocol_version and maps. Connect also issues session_id. Send X-Session-ID on all following HTTP and WebSocket requests. A new session invalidates the old one.
2. GET /maps/skull_tweak for spec, fingerprint, geometry, reference_url. GET /maps/skull_tweak/reference for JPEG. Validate fields against the running trainer. The canonical layout is **26 normal plus 6 big slots**. Preserve that order. Apply screenmap registration using geometry.canonical and the reference JPEG. spec.slots contains the flattened list. xy are reference pixels. u,v are relative to geometry.field. Map observations in the existing network retain their legacy screen normalization.
3. GET /models/manifest?map_id=skull_tweak&fingerprint=<hex> for the optional JSON manifest. GET /models/latest returns raw NPZ and GET /knowledge/latest returns raw JSON, each with the same query. The model manifest includes id, model_id, version, download_url, sha256, knowledge_sha256 and spec. GET /models/{id} returns the full trainer-compatible checkpoint. Use /models/{id}/knowledge to retrieve matching knowledge JSON. Include the map_id and exact fingerprint query on every weights and knowledge GET, even when downloading by ID. Wrong or missing fingerprints return 404. The geometry GET ignores fingerprint and returns X-Sha256 and X-Revision. All returned download URLs are root-relative paths on this server. The published ID wins, including after rollback. Compare hashes, load inference only, freeze per game. Missing map or mismatch means stop. Never upload local weights.
4. POST /sync/inventory {"games":[{"game_id":"<UUID>","sha256":"<ZIP hash>","map_id":"skull_tweak"}],"legacy":[{"sha256":"<ZIP hash>","map_id":"skull_tweak"}]}. Batch up to 500 items each, across all maps. Response lists missing_games (IDs), missing_legacy (hashes), conflicts and known receipts (also already_stored for games). Resend any missing immutable packets. Run this full sequence on first join, reconnect and Sync with Server. Hashes of local model and knowledge may be included in inventory for information.
5. POST /trainers/heartbeat every 5s with status, map_id, game_id, round, lives, money, exploration (0–100), model_id, task, pending_uploads and optional error. Response includes ok=true, server_time and pending_commands. POST /trainers/disconnect when leaving. GET /live upgrades to WebSocket using the same headers. Send {"type":"heartbeat","data":{...}}. Receive {"type":"command","command":{...}} or heartbeat replies. Polling heartbeat works independently.

## Game lifecycle

POST /games/start with game_id, map_id, fingerprint and model_id (a published ID for that map). Offline start may be omitted. POST /games/upload with raw application/zip bytes and X-Content-SHA256. Retry the same bytes and ID. GET /games/{id}/status to recover a lost receipt. Only mark delivered after stored=true with matching game_id and sha256. A receipt includes duplicate, review_state (accepted, held, rejected or pending), training (queued only for a new accepted packet, otherwise not_promised), reason, internal state and published model ID if available. A non-gameplay outcome is archived internally and has public review_state=rejected; it is not a gameplay defeat. Malformed ZIPs/checksum failures return 422 without a durable receipt. A receipt indicates storage, not completion of training. Same ID/different bytes returns 409. Keep rejected files for diagnosis. Use jittered backoff on 429, 5xx and disconnect. Reconnect on stale session. Never retry malformed data in a tight loop.

### Archive (flat ZIP, no paths or screenshots)

- manifest.json contains {"protocol_version":1,"files":{"metadata.json":"<sha256>",...}} covering every other file. No self-hash. Max 32 MiB transfer, 64 MiB unpacked. See client_example.py.
- metadata.json contains game_id, device_id, map_id, fingerprint, model_id, mode, hero, started_at, ended_at and exploration. Mode test and hero silas for the initial profile. Fingerprint is SHA-256 of the canonical fingerprint_body in profiles/skull_tweak/profile.json (Cursor btd6ai.dist.protocol.fingerprint, map_revision 1). Compare local encoder and game settings before claiming compatibility.
- result.json contains outcome (victory, defeat, aborted, interrupted, technical_failure, lost_tracking or timeout), rounds_done (completed rounds, 0–95 for Test), total_reward and optional lives. Non-gameplay outcomes are archived without learning.
- replay.npz stores s,s2 float32 [n,392], a int32 [n], r,d,g float32 [n], m2 bool [n,1038], scalar n and i integers. Use i=n for a flat episode. One row per recorded decision, chronological, finalized after all delayed penalties. g is gamma ** k. No pickled arrays. Up to 8,192 rows. Incomplete games can omit replay.
- actions.jsonl has one object per replay row, with zero-based step and action, plus optional timing, masks, reason and exploration. towers.json is an array with tower_id, name, slot and optional intended and actual normalized [u,v], tiers, cost, pops etc. pops.jsonl is optional. Use null for unknown pops. rewards.json contains the reward breakdown. Do not rescore.
- knowledge_delta.json carries only new events. Supported arrays are observations [{"field":"type_eff","key":"dart_monkey","value":10.2}] for type_eff, build_eff, path_eff, hero_eff, combo_eff and slot_eff using the original BuildModel keys and raw per-event efficiency, and openings [{"field":"open_rec","key":"dart_monkey|3","success":true}] for open_rec/open_exact. Send pre-smoothing samples in original update order. Do not send cumulative counters. Server derives visits from replay, last game from towers and scores from result. Optional prices [{"field":"place_cost","key":"dart_monkey","value":215}] also supports upg_cost. Keep machine-specific failures local.
- diagnostics.json may include ocr_failures, placement_failures, invalid_money_reads, repeated_frames and tracking_lost. Bad or ambiguous games can be held for inspection. Cursor diagnostic flags low_ocr_confidence and repeated_observation_hash hold complete games. A repeated valid strategy alone is not a flag.
- POST /sync/import with a historical archive in the same wire format, or a legacy ZIP with manifest, metadata, replay.npz and optional knowledge.json. For the latter set metadata.legacy=true, supply stable game_id and verified provenance fields as above, omit model_id if unknown. Never invent compatibility. Unknown history is held. Legacy replay undergoes transition-level deduplication and requires review. Aggregate historical knowledge stays archived, never added automatically.

## Exactly five Discord controls

Command fields are command_id, trainer_id, session_id, operator_id, action, params, issued_at, expires_at. Accept stop or resume (one toggle), skip_round (requires active game ID, unpaused and not killed; params.game_id identifies that game), kill (Kill Switch), clear_kill (clear latch, stay paused until explicit Resume), sync (full join and inventory), exploration (params.percent in [0,100]). No arbitrary input. No slash commands. Acknowledge received, then applied, rejected, timed_out, or failed with optional reason via POST /commands/{id}/ack {"status":"applied","reason":"..."}. For sync acknowledge before replacing the session. Deduplicate IDs across both transports, enforce expiry, reject stale targets. Never let Stop, Resume or a sync clear the local kill latch. Only explicit authorized clear_kill or a local clear may release it; require session/device/expiry/dedup validation and persist the pause before clearing. Report kill_latched=false and paused=true only after success. Older trainers reject clear_kill; the server does not change the latch optimistically. Idle heartbeat game_id=null is online and permits Stop, Resume (if paused), Kill, Sync and Exploration. Skip Round must also be rejected by the trainer if the game ID differs or the wave is active. Respond to a local F10 independently of any network operation.

## Profile scope

Production v1 maintains one provisioned fingerprint per map, with hero, mode, geometry revision, action/observation layout, and scoring in that fingerprint. Other fingerprints are rejected, rather than mixed into the replay. Future multiple-fingerprint storage needs a separate migration. No public trainer-side admin publication or command route exists; the root /admin/command is administrator-authenticated for the dashboard.

## Canonical terrain sweeps (additive v1 extension)

Two independent revisions are intentional. map_revision (also geometry
response revision / X-Revision) identifies the fixed action layout and remains
in the existing fingerprint. sweep_revision (X-Sweep-Revision) identifies
terrain-only evidence in the fixed reference frame. Original sweep is 1.
Approved terrain revisions do not change map_revision, fingerprint or weights.
spec.geometry_sha256 is the immutable seed checksum; active_geometry_sha256
is the canonical encoding hash of the returned nested geometry. X-Sha256 is the
exact response byte hash and must be verified before parsing. The reference
JPEG hash is geometry.reference_sha256 (also X-Sha256 on its route).
GET /maps/{id}?sweep_revision=N optionally fetches a specific published
revision; omit N for current. The inventory geometry entry and connect reply
include sweep_revision. Heartbeat adds current_sweep_revision and
sweep_assignments. Freeze validated geometry and weights for the entire game.
Report map_revision, sweep_revision, alignment_status (verified / failed /
waiting etc.), finite alignment_rms and disabled_slots (count) in heartbeat.
Record sweep_revision and alignment_verified:true in metadata.json only after
validating the actual runtime slot mapping and geometry. This attestation is
not independently measured by the server. If sweep_revision is given but no
verified alignment is attested, the game is held. Missing revision is tolerated
for original revision 1 legacy clients; after publication of revision 2+
those packets are held. Previously published older revision games with valid
alignment are accepted, allowing in-progress games and offline caches.

GET /sweeps/assignments -> {"assignments":[job,...]} for the authenticated
device, or read heartbeat.sweep_assignments. Job fields include id (UUID),
map_id, device_id, base_revision (terrain sweep), status, created, updated,
reason, published_revision, sha256, decision, changed_cells, has_candidate.
GET /sweeps/{id} returns that job to its assigned trainer even after review.
POST /sweeps/{id}/claim, body device_id and session_id, returns the job in
scanning state. Must have connected to the requested map; current heartbeat
must be idle, not killed. Claim is idempotent. No game inputs while claiming.
POST /sweeps/{id}/fail (same credentials, reason) records unsuccessful work.
POST /sweeps/{id}/submit with credentials plus this JSON envelope:

{
 "map_id":"skull_tweak", "map_revision":1, "base_sweep_revision":1,
 "fingerprint":"<exact existing profile hash>",
 "reference_sha256":"<exact published reference JPEG hash>",
 "reference_screen":{"w":2880,"h":1800},
 "field":[60,117,2400,1733], "step_x":20, "step_y":20,
 "water_scanned":true,
 "land_grid":["<118 binary digits per row>", "... 81 rows total ..."],
 "water_grid":["<same dimensions>", "..."],
 "source":"<brief scan and alignment provenance>"
}

Use values from GET /maps/{id}: nested geometry.field (array),
geometry.canonical.frame, geometry.scan.step_x/step_y, geometry.reference_sha256,
top-level fingerprint/map_revision, and sweep_revision. Both masks must be
binary string rows of exactly the original shape, no overlap. Submit only
the completed probes transformed/resampled to the fixed reference grid.
Every existing canonical slot's nearest lattice sample must retain its
terrain kind. No changed slot IDs/locations or coordinate frame accepted.
The reference image and original slot/aim metadata never change in this
terrain-only workflow. Unplaceable includes unknown; do not invent data.
HTTP 200 returns submitted job (not publication). Resend identical candidate
under same ID if reply lost, even after approved/rejected; changed submission
for same ID is 409. Credentials/session can change between retries. Wrong
owner 403; stale/cancelled/incompatible 409; malformed masks 422. If validation
fails, correct the candidate or report fail; never bypass or coerce slot identity.

Legacy terrain-only routes remain for older clients; the Maps dashboard now only assigns/regenerates/publishes full calibrations. Unresolved legacy jobs may be dismissed there.
No new Discord commands/buttons. Assignments survive reconnect/restart;
one unresolved request/proposal per map. The client must only scan at a safe
idle boundary, honor local stop/kill, check for cancellation, and not overwrite
the currently approved geometry until the server publishes a revision. No
arbitrary screenshots or model files in the sweep payload. 1 MiB JSON budget.
New/unprovisioned maps and layout changes remain explicit profile migrations.

## Operator-prepared full calibration, fixed 64 slots (additive v1)

Use idle connection with map_id omitted/null for a not-yet-provisioned map.
GET /api/v1/calibrations/assignments returns {"assignments":[...]};
heartbeat.calibration_assignments is the array itself. Both list active assigned/scanning jobs: id, map_id, device_id, base_fingerprint (null for new),
base_revision (0 for new), status, weights, slot_count=64. Do not use normal
game-start or uploads for this challenge. Claim POST /api/v1/calibrations/{id}/claim
with prepared=true only after explicit local confirmation. POST .../fail with
reason; GET .../{id} retrieves status/cancellation. Heartbeat with calibration_job_id returns calibration_status (that device's matching job or null), including submitted and terminal states. A terminal unknown-map job on idle heartbeat is normalized to no map; arbitrary unknown maps or games there are still rejected. Omit calibration_job_id/phase when playing normal games. Optional calibration_detail is short diagnostic telemetry. POST .../submit with immutable
JSON (see integration handoff). Existing map uses its canonical reference frame,
field, step_x/y and reference SHA. New map provides a bounded full-frame JPEG
(reference_jpeg base64 <=400000 decoded bytes, matching aspect and SHA), canonical
screen and field and lattice steps. Four equal binary row-string grids:
land_grid, water_grid, large_grid (subset of land), track_grid (clean centerline),
shape floor((end-start)/step)+1 in each axis, at most 30000 cells. Also map_id,
base_fingerprint, base_sweep_revision, prepared, land_scanned, water_scanned,
large_scanned, track_complete, alignment_verified (all true), frames >=10,
bloon_color purple/blue, round_end victory/wave_empty. No raw video. Existing map
reference is not replaced. Only approved trainer may submit; same logical JSON
retries under same ID are idempotent. The server trusts operator/registration
attestation and checks grid plausibility, not actual BTD6 challenge rules.

Admin request POST /admin/calibration_request: {map_id,id:device_id,prepared:true,
weights:{proximity:35,coverage:30,dispersion:25,clearance:10}}. Preview GET
/admin/calibrations/{id}; regenerate POST /admin/calibration_regenerate {id,weights};
approve/reject/cancel via /admin/calibration_approve, calibration_reject,
calibration_cancel {id}. Operator reason is optional on all full-calibration admin operations; audit text is generated automatically. Trainer failure reason is still required. Preview includes geometry.scan.canonical_slots,
track_grid, dartling_spot, slot_aim. Server fixes 64 slots (not configurable).
Admin preview additionally includes track_review with reported round_end,
bloon_color, usable_frames and slot_track_overlaps (slot IDs whose nearest
canonical lattice cell overlaps the submitted track). This is advisory:
a track raster can overlap a retained slot due to rounding or an overpass.
Review the rendered map; no existing slot ID is changed. Preview verifies
proposal, source calibration payload and reference checksums.
After a failed scan, assign a new full calibration ID. A verified local
terrain checkpoint may be reused by the same trainer for a track-only retry
of the same prepared challenge and exact canonical identity, but submit the
complete existing schema for the new job. No partial publication or reopening
terminal jobs. No new trainer payload fields required.

For already expanded maps, regenerate preserves all 64; weights only change
selection of newly added positions, never learned coordinates.

64-slot fingerprint: continuous slot IDs 0..63, same tower ordering, 392 inputs,
1934 outputs (142 + 28*64), hidden [128,128], unchanged reward and hero/mode.
Install exact server geometry/brain atomically at the game boundary. Rebuild
BuildModel and DQNAgent with server dimensions; clear local incompatible replay
from active agent but preserve its archive. Keep original 16 board records and
screen-normalized observation semantics; occupied fraction is taken/64. For
placement use spec.slots order, not ordinary+large concatenation of scan lists.
Global aim geometry.scan.dartling_spot (canonical px), per-slot optional
geometry.scan.slot_aim[id]. Convert through validated registration. Existing
32-slot owners must reconnect/resync before starting next game; old layout
packets are archive-only and old model downloads under new fingerprint return
404. No reward, Discord controls or launch behavior changed.

### Reward-only telemetry update
No route or archive member changes. New game clients send {} or price-only
knowledge_delta.json. Legacy observations/openings and retired changed-key
fields are ignored; they never alter replay returns or the active knowledge.
The server records only actual placement usage, prices and run metadata.
The profile fingerprint continues to be authoritative: 392-input legacy
remains accepted until explicit per-map migration. New schema:
  obs_dim: 1144
  obs_schema: 7+5T+T_target+9_threat+64*13+64*2_age_v2
  board_slots: 64
  tower_feats: 13
  preprocessing: legacy-screen-normalized-v1+reward-only-raw-v2
  n_actions: 1038 (32 slots) or 1934 (64 slots), unchanged
First 184 globals and first 16 tower records retain their exact legacy
meaning. The next 48 records use the same 13 fields. At 1016+2*n store
normalized completed-round age and at 1017+2*n normalized pop-read age
for tower record n; -1 denotes unknown or unoccupied. See the trainer
handoff for complete producer requirements. Fingerprint from server's
fingerprint_body; do not mix profile shapes or change scoring.
