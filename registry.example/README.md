# registry.example/

Template for the private `registry/` directory (git-ignored in this repo).

```bash
cp -r registry.example/channels registry/channels      # then edit
cp registry.example/model_families.json registry/model_families.json
cp registry.example/x_distribution.json registry/x_distribution.json   # only for X article publishing (handle must match $X_TARGET_HANDLE)
```

* `channels/<key>.json` — one file per YouTube channel. `<key>` is any slug (e.g. `channel-a`).
  Set `VS_ACCOUNT=<key>` (or pass `--profile <key>`) to pick the **single** browser account the
  browser-driven steps use. `google_account` / `donut_publish_profile` hold the Google address that
  must be signed in to the live browser profile; `donut_profile_id` is the Donut profile UUID.
* Projects live in `projects/<key>/<YYYYMMDD-slug>/` (git-ignored).
* Real configs, ledgers, usage records and account lists must never be committed.
