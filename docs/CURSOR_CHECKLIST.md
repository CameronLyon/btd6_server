# Cursor integration checklist

The server implementation is independent of the trainer. Run the test below against the trainer before starting any real games. Do not start the mock server on port 8765 alongside this one.

## Local test

From the installed server repository, first run Setup.bat. In PowerShell use

```powershell
$env:BTD6_TRAINER = "$HOME\OneDrive\Desktop\btd6_ai"
& "$env:LOCALAPPDATA\BTD6Server\venv\Scripts\python.exe" -B -m unittest tests.test_cursor tests.test_session -v
```

The optional integration tests import the trainer's btd6ai modules. If those modules require extra gameplay packages, use the trainer's own Python environment to run the same tests from the server repository. The tests use a temporary data directory and loopback port. They do not need a running BTD6 client or a Discord connection.

## Required behavior

1. Keep runs/_distributed/identity.json and temporary cache files out of source control. Each computer generates its own device UUID and token. Enter the server root URL, not the /api/v1 prefix. Approval of an unexpected device must be explicit on the host.
2. First contact returns 403 pending registration. Give the operator a reconnect path after approval. Clear any previous auth_blocked flag on a fresh session. A revoked token must never silently re-register.
3. Apply the server hero, recompute slot fingerprints after loading the map, then verify the final fingerprint against the server before the first click. For Skull Tweak, revision 1, Test and Silas the expected value is 2f376f5c0fd77749b0553fe28b35d8d0342249c7d985c61d929492b033778277. Use the same 32 ordered points even if some are unavailable on a given device. Reference pixels are 2880 × 1800. Account for aspect-ratio differences by registration, not a blind resize.
4. DistSession.attach calls agent.install_published(path). Validate the 392→128→128→1038 model before replacing active inference weights. Keep learning disabled on the trainer. Refresh the active Knowledge object from the matching server file before taking the pregame snapshot. The cache alone is insufficient.
5. On every new game, synchronize before taking the model snapshot. A new model, geometry or knowledge received during a game must remain pending. Respect a server rollback even if a local model has more updates. Preserve the server's model ID when hashes match across different publications.
6. On Sync with Server, start a fresh registration, connection and inventory cycle. Reuse the device identity and local immutable upload queue. Acknowledge the old command before rotating its session. Keep offline games separate by map. Confirm durable storage and the game ID and SHA-256 before retiring a pending archive.
7. Make send_heartbeat read staged_model consistently. Advertise the actual exploration percentage and command outcome. Use the command's id to deduplicate delivery through WebSocket and heartbeat. A local latched kill cannot be undone remotely.
8. The server accepts btd6ai.gamezip.v1. Use result.summary.ret or rewards.final.total and result.last_round for completed episodes. Include original model ID, model hash and the fingerprint used at game start. Preserve incomplete games as technical evidence. Do not mark them as defeats.

## Full integration pass

The live client should request approval, fetch the server profile and model, receive an exploration change through both supported transports, acknowledge it, submit a game, see a durable receipt, and obtain a newer server checkpoint. Verify the first real game against the dashboard before beginning unattended training. This step also checks that the trainer's current vision, keyboard and game reset behavior works on the specific PC.
