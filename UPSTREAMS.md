# Upstream Sources

`vendor/huawei-health-cloud-export/` is a Git submodule pinned to a public commit
from [Ithrael/huawei-health-cloud-export](https://github.com/Ithrael/huawei-health-cloud-export).
It is kept under `vendor/` so the scripts used by `bridge/` have an explicit source
without treating the user's research checkout as part of this repository.

A local research checkout may live at `research/huawei-health-cloud-export/`;
that directory is ignored by Git and is not a push target. Update the submodule
deliberately; do not copy `.secrets/`, `exports/`, or other personal data.
