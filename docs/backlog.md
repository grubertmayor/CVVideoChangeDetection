# Backlog (deferred tasks)

Tasks agreed with the user but not scheduled yet. Take one only when the user asks; move it to the task's own
progress table when work starts.

| Task | Why | Notes |
| --- | --- | --- |
| Proper `bgslibrary` submodule: fork + `.gitmodules` | Today `bgslibrary` is a gitlink without `.gitmodules`, so a clone from GitHub has no pybgs and no pixi env; cloud reviewers can only read the code. | Fork the upstream bgslibrary, commit the local `pixi.toml` changes there (`docs/bgslibrary-pixi.patch`), add `.gitmodules` pointing at the fork. |
