# BTD6AI training server

Run a single Python learner for multiple Windows trainers. The included Skull Tweak profile starts with Silas in Test mode, the PR #1 network and 5,788 merged samples. No BTD6 installation, trainer checkout, Steam, GPU or Discord bot is needed on the server.

## Start on this computer

1. Open **Start_Server.bat** from the installed Git checkout. It creates a separate Python 3.11 environment in %LOCALAPPDATA%\BTD6Server\venv and installs requirements on the first run or if a required module cannot import. Use uv or Python 3.11 with pip. The first setup needs access to the Python package registry. Run Setup.bat again after dependency changes.
2. Keep the console open. Visit **http://127.0.0.1:8765/**. Paste the contents of **%LOCALAPPDATA%\BTD6Server\admin.key** into the dashboard. Open that file in Notepad on the host. The administrator key stays out of Git. Sign out of shared browsers.
3. For Cursor’s distributed trainer, set its base URL (including port, without /api/v1), launch it, and open **Trainers → Connection requests**. Compare its UUID on both computers before choosing **Approve**. A first-time request returns 403 while pending. Restart the trainer after approval. Its device key stays on that PC. Keep runs/_distributed/identity.json out of Git and OneDrive shares. Alternatively, **Add trainer** issues a token for a client that accepts a supplied credential. Never give the admin key to a trainer. Use **Trainers → Revoke token** to disconnect a device.
4. Use **Ctrl+C** in the server console to shut down. Run only one server per data folder. The same data survives switching between local and Tailscale launchers.

### Connect a second PC

Have Tailscale installed, connected and authorized on both devices. Allow only intended machines to reach the server on TCP 8765. Stop the local instance and use **Start_Tailscale.bat**. The console prints the exact private address for trainers. The host dashboard stays available on loopback. The launcher refuses to bind publicly or substitute a LAN address when Tailscale is missing. It does not change firewall rules. Test the remote connection by visiting /api/v1/health at the displayed trainer address. Keep the host awake. No public port forwarding is needed.

For manual startup with an activated environment use **python server.py** or **python server.py --tailscale**. Optional flags include --data PATH, --port 8765, --issue LABEL and --backup. A separate --data folder creates a separate training history.

## Server behavior

- **Overview** displays live server statistics, the last 40 historical and server scores, and tower observations. Server win rate uses accepted, trained games since setup. The imported episode counter remains distinct.
- **Trainers** shows heartbeat telemetry. A trainer is offline after 18 seconds without a heartbeat. Stop is a reversible automation pause. Skip Round requests a single valid start-round action. Kill Switch is a latched emergency stop. The button changes to Kill Switch Off when the trainer reports it latched; an updated trainer can clear it remotely or locally, remaining paused until Resume. Older trainers require local reset. Skip Round is disabled when no active game is reported. Sync triggers complete inventory comparison. Exploration controls local epsilon. The client enforces input safety. An offline PC cannot receive remote stops.
- **Games** lists receipts, game outcomes, rewards and processing state. The server validates hashes, dimensions, IDs and finite values, then stores the original ZIP before acknowledging it. Same bytes plus same ID return the existing receipt. Altering the archive while keeping its ID causes a conflict.
- **Knowledge** presents tower and placement evidence. The learner updates action counts, per-tower statistics, opening records, recent scores and prices from eligible events. Missing pop readings stay unknown. Calibration failures and click offsets are device-specific.
- **Models** lists published versions. Restore republishes the selected network and its optimizer while keeping the latest replay and knowledge. Each accepted game produces a new version after the original 200 updates. The working ring holds 50,000 samples. Immutable checkpoints and games are retained. Monitor disk usage. No automatic pruning is enabled.
- **Irregularities** holds identical replay sequences under different game IDs, invalid telemetry patterns, repeated observations and historical imports. Operators can hold future submissions, reject individual packets or release inspected ones with a reason. A trainer hold also prevents queued and in-progress jobs from publishing. Unholding a device does not automatically approve its backlog. Rejected outcomes remain auditable. Technical failures are archived without a defeat penalty. Raw legacy replay files appear separately under Historical files. Verify their map, hero, mode and exact action layout first. Verify layout creates a held packet. Release only after confirming its source. Replay rows are compared against all stored transition hashes. Do not release a Quincy replay into Silas or re-import either original run of the merged seed. Cumulative JSON history is retained for inspection and never summed automatically.
- **Activity** shows recent audit entries. Keep a copy of the server console for detailed errors.

## Discord (optional)

Only the server runs the bot. Set BTD6_DISCORD_TOKEN, BTD6_CHANNEL_ID and BTD6_OPERATOR_IDS (comma-separated numeric Discord user IDs) in the server process environment. Give the bot view, send, embed and message history permissions for the chosen channel. Start **Start_Tailscale.bat --discord** from that environment or run **python server.py --tailscale --discord**. This explicitly enables posting. Keep credentials out of source, client ZIPs, terminal screenshots and commits.

The bot edits one message per trainer. The five controls are Stop/Resume, Skip Round, Kill Switch/Kill Switch Off, Sync with Server and Exploration. There are no slash commands. Only allowlisted users in that channel may request actions. A sent request does not establish that it executed. Look for confirmation. Use local F10 if the connection fails.

## Data and recovery

The checkout contains source and seed artifacts only. Live state defaults to %LOCALAPPDATA%\BTD6Server. SQLite, secrets and live model files should stay outside OneDrive. The index points to immutable checkpoint files. Updates publish only after all files are saved. A restart requeues interrupted jobs and invalidates sessions. Trainers should reconnect and compare inventory.

Use **Models → Back up all maps** for a consistent snapshot. Only folders with a COMPLETE marker are finished. Backups include training data and hashed trainer credentials. Keep them private. To inspect or recover, stop the server and copy a completed snapshot to a fresh local directory. Start with --data pointing to that copy. A new admin key is created if missing. Do not run both copies against the same trainers.

## Client integration

Send docs/PROTOCOL.md, profiles/skull_tweak/profile.json and client_example.py to the trainer developer. Keep the fixed reward constants and disable Monkey Knowledge. Connect using a separate device identity and the server-returned model ID. Never compare model freshness by local optimizer count. Use the server fingerprint and verify the corresponding local inputs. Immutable game IDs must survive retry and restart.

The supplied map is **26 ordinary + 6 large slots**, ordered exactly as the original 32-action-slot configuration. The scan and JPEG support alignment. Validate the actual UI and terrain on every machine. Use the trainer's registration transform when aspect ratios differ. A simple screen stretch can shift decisions off the map.

To add a map, supply a matching directory profiles/<map_id> with profile.json, validated geometry.json, reference.jpg, model.npz, knowledge.json and replay.npz using the same profile contract. Use a reviewed profile for that map. Never rename a Skull Tweak checkpoint to initialize a different layout. Version 1 permits one compatible mode/hero/layout per map. New layouts require explicit migration. Unknown maps are refused.

## Verification

Run **Run_Tests.bat** or **python -B -m unittest discover -v**. The suite uses disposable databases. To also verify the trainer interface set BTD6_TRAINER to the trainer checkout containing btd6ai/dist. The integration test imports those Python modules without launching the game. No test connects to Discord.

For an independent HTTP smoke test, use a disposable directory, issue a token with **python server.py --data demo-data --issue demo**, set BTD6_DEMO_TOKEN to that token and run **python server.py --data demo-data --port 18765**. In a second terminal run **python client_example.py --disposable** once. These synthetic samples must never be sent to a real learner.

## Maps and published terrain

Open Maps and choose a provisioned map using the dashboard map selector. The
published reference, terrain, track (if calibrated), numbered slots, and Dartling
aim are shown together. Expand trainer alignment or publication history only if
needed. Full calibration is the sole assignment workflow in this dashboard.
Older terrain-only API routes remain available for backward compatibility and
their revisions are preserved. An unresolved old assignment/proposal can be
explicitly dismissed from the full-calibration card; no published data is changed.
A headless server cannot use the game screen itself.

A game using a verified older sweep may finish and upload, but stale-layout
games after 64-slot expansion are archive-only. Trainers verify the screen and
fetch the new published revision at a safe game boundary.

## Full map calibration (64 slots)

An operator prepares the correct empty custom one-round challenge before
requesting full calibration. The server does not create challenges or configure
the game. In Maps, enter the canonical map slug (including a not-yet-provisioned
one), choose an online trainer, confirm preparation and select Assign full calibration.
Leave the Map ID blank to use the selected map. No operator reason is required;
the server generates its audit decision automatically.
The trainer confirms locally before claiming. It sweeps terrain and records a
complete slow purple/blue Bloon wave. No calibration actions count as training.
The server validates a canonical lattice, generates a 64-slot proposal and
computes a common Dartling target and alternative per-slot targets. Proximity,
coverage, dispersal and clearance weights can be adjusted and the proposal
regenerated without rescanning. Select Preview on the submitted job, review the
map, and publish or reject (no typed reason). This does not change the live layout until
approval. An existing 32-slot layout keeps IDs 0-31 and their exact positions,
and appends 32 new slots; later full calibrations preserve all 64 positions.
A conflicting previously approved slot invalidates the proposal (rescan rather
than silently move its meaning). New maps start with separate fresh weights,
empty knowledge/replay, and use the existing Test/Silas 28-tower profile family.
The server does not prove that a challenge has the correct rules; the trainer
and operator must verify it.

Publication: finish current games and allow the queue to drain. The 32-to-64
migration remaps action outputs, replay actions/masks and visit counts, adjusts
occupied fraction feature 6 and corresponding first-layer weights, preserves
hidden/target weights and historical rewards and initializes new output columns.
Adam moments are reset for the new parameterization. The old checkpoint and
archives remain; incompatible previous-layout game uploads are archived without
training and old checkpoints cannot be restored into a new layout. Back up first.
The active profile is stored transactionally in SQLite; source seed files are not
modified. See docs/PROTOCOL.md and Cursor_Calibration_64_Slots.txt for integration.

## Reward-only tower learning
Tower effectiveness and opening-outcome estimates are retired. The server
ignores legacy effectiveness/opening deltas rather than rejecting otherwise
valid gameplay. Technical price changes still follow the existing checks.
Archived packets and checkpoints remain immutable. On normal server startup,
an active checkpoint with obsolete knowledge receives a new clean knowledge
version with identical weights and replay. The dashboard reports placements
recorded in newly trained games, not inferred effectiveness or tower quality.
Reward calculation and replay targets are unchanged.

The default observation width remains 392 until the operator explicitly
migrates a map after upgrading the trainers. Use the same Python environment
and data directory as normal server startup:
  python server.py --expand-observations skull_tweak
Stop the server first, back up all maps, finish in-flight games, review held
packets, and drain the queue. A new fingerprint and model version is published:
184 global + 64x13 unchanged raw tower records + 64x2 age/read-age = 1144.
The previous 392 input columns and weights are retained; new first-layer
weights are zero, and old replay rows have zero additional tower records and
-1 unknown ages. Rewards, actions, map positions, and old archives are kept.
Older-schema packets uploaded afterward are archived and cannot be directly
released; old model weights cannot be directly restored into the new schema.
There is no automatic observation-width change when installing this update.
