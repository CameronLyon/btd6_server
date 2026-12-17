# Origin of the seed

This project contains a subset of the numeric trainer in CameronLyon/btd6AI at merge 2ef6b9e0120a610861d65ef595f6ecc68508f73c. The source of central/learner.py is btd6ai/dqn.py. The server retains the network, optimizer, replay and final-return update functions. Local action selection, migration functions and gameplay are omitted.

The Skull Tweak Test seed uses Evan's 18-game model with Silas, the merged 5,788-row buffer and reconciled statistics. Device-specific click offsets and transient failure counters are cleared. The reference JPEG is from the trainer's shipped map alignment test data. Geometry combines the original 26 normal slots with six large slots in that exact order. The scan is a placement probe, not a complete classification of every obstacle. The seed includes historical data from different PCs. Its past calibration cannot be independently reconstructed. The server does not contact GitHub or write to the trainer.

The initial model has SHA-256 0185564b69e519ac3a461dad0f3bc0954ac50b7d5343e95efd3f758b1d1cfe49. The PR #1 code calls the learner DQN, but its actual training target is the finalized replay return. Preserve this when comparing updates. No reward recomputation is applied.
