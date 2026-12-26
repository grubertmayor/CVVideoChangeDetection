# S16: old branch closed, interface, light, small people, edge, stabilisation (branch feature/s16)

Task: `docs/s16-light-edge-ui-prompt.md`. Base: `master` 22c4e45. Order: R → B → L → S → E → N.

## R. The unfinished branch feature/s15-rest

- Merged into feature/s16. The rule «who comes out from behind something is proven by an edge» has its own switch
  `tracker_edge_proof_enabled`, off = the proof of S15.
- `test_the_whole_hand_goes_to_the_track_of_its_larger_part`: with the rule the hand is confirmed on frame 4 (0.19 s, reason
  `motion`) instead of frame 5 (0.25 s, `large`), on the same track. The test now runs to frame 5, demands the confirmation there
  on that track and accepts both reasons.
