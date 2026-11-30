# Releasing

This page is for maintainers. It describes how a version is cut, which tests gate each published
image, and the one-time repository setup the pipeline depends on. To run a published image, see
[Quick Start](quick-start.md).

## What runs when

| Trigger | Tests | Images | Published as |
|---|---|---|---|
| Pull request | Full suite, plus evals and tutorials | Built, loaded, smoke-tested, **discarded** | nothing |
| Push to `main` | Full suite | Built and pushed **after** the six lint and test jobs pass | `:main`, `:sha-<7>` |
| Tag `vX.Y.Z` | Full suite, re-run against the tagged commit | Built and pushed after tests **and a human approval** | `:vX.Y.Z`, `:latest` |
| Tag `vX.Y.Z-rc.N` | Same | Same | `:vX.Y.Z-rc.N` only — `:latest` does not move |

`.github/workflows/build-images.yml` has no `push` or tag trigger of its own. It exposes
`workflow_call`, and publishing is granted by whoever calls it — `tests.yml` for `main`,
`release.yml` for a tag. That is what makes the gate real: GitHub Actions has no cross-workflow
`needs:`, so a build workflow with its own tag trigger would publish from a red commit.

The workflow builds **nineteen images**: the twelve below plus seven `<service>-dotnet` images for the .NET stack (see [azure-deployment.md](azure-deployment.md)). Eleven are the services `docker-compose.demo.yml` runs:
the orchestrator, five specialists, `auth-server`, `outbox-worker`, `mcp-product`, `mcp-inventory`
and `frontend`. The twelfth is `db-init`, a one-shot database bootstrap job used only by the
[Azure deployment](azure-deployment.md).

## Image tags

| Tag | Meaning | Use it for |
|---|---|---|
| `:sha-<7>` | One immutable image per commit on `main` | Debugging, rollback |
| `:main` | Rolling tip of `main`, tests green | Trying the newest work |
| `:vX.Y.Z` | An immutable release | Pinned deployments |
| `:latest` | The newest **release** | `docker-compose.demo.yml` |

`:latest` deliberately tracks the newest release rather than the tip of `main`. A first-time
visitor running the demo compose file should land on something that passed the full gate and a
human check, not on whatever merged an hour ago.

## Cutting a release

1. **`main` is green.** Check `tests.yml`, `evals.yml` and `tutorials.yml` on the commit you intend
   to tag.

2. **Set the version everywhere.**

   ```bash
   python scripts/bump_version.py 1.2.0
   ```

   This updates `agents/python/pyproject.toml`, `web/package.json` and
   `agents/dotnet/Directory.Build.props`, and opens an empty `CHANGELOG.md` section.

3. **Write the changelog entry.** Fill in the section the script opened. Delete anything that is
   not user-visible — a refactor with no behavioural change does not belong here. Write it the way
   the existing entries are written: say what was broken and for how long, not "improved
   reliability".

4. **Commit and push.**

   ```bash
   git commit -am "chore: release 1.2.0"
   git push
   ```

   Wait for `main` CI. It will publish `:main` images; that is expected.

5. **Tag.**

   ```bash
   git tag v1.2.0 && git push origin v1.2.0
   ```

6. **Approve.** `release.yml` re-runs the full suite against the tag, checks that the tag matches
   `pyproject.toml` and that `CHANGELOG.md` has a matching section, then waits on the `release`
   environment. Review the results and approve: open the run in a browser, click **Review deployments**,
   tick `release` and choose **Approve and deploy**. The GitHub mobile app shows the run as waiting but
   offers no approve button.

7. **Verify the images are pullable anonymously.**

   ```bash
   docker logout ghcr.io
   docker pull ghcr.io/nitin27may/e-commerce-agents/orchestrator:latest
   docker manifest inspect ghcr.io/nitin27may/e-commerce-agents/orchestrator:latest \
     | grep architecture
   ```

   Expect both `amd64` and `arm64`. A failure here almost always means a new package was created
   private — see below.

8. **Update the docs site.** The "Where the project is" section on the home page names the current
   version.

## One-time setup

Each of these fails **silently** if skipped — nothing errors, the wrong thing just happens quietly.

### The `release` environment

Settings → Environments → New environment → `release`, with **Required reviewers** set to yourself.

Without it, `environment: release` in `release.yml` is a no-op. The approval job succeeds
immediately and the release publishes with no human in the loop, with nothing in the log to
indicate a gate was expected.

### Package visibility — nothing to do

Packages published by a workflow in a **public** repository inherit that repository's visibility,
so they are created public and are anonymously pullable straight away. Nothing to click.

This is verified, not assumed: on the first CI publish of `auth-server`, `mcp-product` and
`mcp-inventory`, an anonymous `docker manifest inspect` (after `docker logout ghcr.io`, no stored
credentials) succeeded for all three.

The advice you will find elsewhere, that GHCR packages start private and each needs flipping by
hand, applies to packages published from a **private** repo or with a personal access token. It
does not apply here.

It is still worth checking after the first publish of any *new* image, because the failure is
quiet — a private package fails with an authentication error that reads like a network problem.
Check it the way a visitor would:

```bash
docker logout ghcr.io
for i in orchestrator product-discovery order-management pricing-promotions \
         review-sentiment inventory-fulfillment auth-server outbox-worker \
         mcp-product mcp-inventory db-init frontend; do
  docker manifest inspect ghcr.io/nitin27may/e-commerce-agents/$i:latest >/dev/null 2>&1 \
    && echo "  public   $i" || echo "  PRIVATE  $i"
done
```

### Retention — already automated

GHCR has no built-in retention setting, so `.github/workflows/package-cleanup.yml` is the policy.
It runs weekly across the eleven demo packages, keeps the most recent 20 versions, and never touches
`:latest`, `:main`, or any `:vX.Y.Z` tag. `db-init` is not in its matrix, so that package is not pruned.

Two things would otherwise accumulate without limit: one `:sha-<7>` tag per commit on `main`, and
untagged versions — a multi-arch build pushes a manifest list plus one image manifest per platform,
and the platform manifests are orphaned when the tag moves. The second is the larger source by
volume and is invisible in the packages UI unless you go looking.

Run it once by hand before trusting it. The default for a manual run is a dry run:

```bash
gh workflow run package-cleanup.yml -f dry_run=true
gh run watch
```

## Versioning

Semantic versioning. The **git tag is the source of truth**; the three version files are synced to
it by `scripts/bump_version.py`, and `release.yml`'s `version-check` job fails the release if they
drift.

Without that check the files drift from the tag, and a version named in the README but never
tagged does not exist as an artifact anyone can pull.

CI runs the same check:

```bash
python scripts/bump_version.py 1.2.0 --check
```

## When a release goes wrong

**Bad tag, nothing published yet** — delete it and start over.

```bash
git tag -d v1.2.0 && git push --delete origin v1.2.0
```

**Bad tag, images already published** — do not delete or overwrite a published tag. Ship
`v1.2.1`. Anyone who pulled `v1.2.0` has it; silently changing what that tag points to is worse
than a bad release.

**`:latest` points at a bad release** — cut the fix as a new release. `:latest` moves forward with
the next successful release; it is never moved backwards by hand.

## Gotchas

- **`build-images.yml` has no trigger of its own.** It is called by `tests.yml` (for `main`) and `release.yml` (for a tag); a build workflow with its own tag trigger would publish from a red commit.
- **The release waits for a human.** `release.yml` stops at the `release` environment until the maintainer approves it; nobody should approve it through the API on their behalf.
- **Approve in a browser.** The GitHub mobile app lists the waiting run but has no **Review deployments** button.
- **Never move a published tag.** Fix forward with a new version.
- **`db-init` is a twelfth image** used only by the Azure deployment, and the GHCR packages must be public for that path.

## Azure workflow

`.github/workflows/azure.yml` is separate from the release pipeline and never publishes anything.

| Trigger | What runs | Credentials |
|---|---|---|
| Pull request touching `infra/`, `azure.yaml`, `scripts/azure*` | `offline`: Bicep build and lint for every module and every `infra/ci/*.bicepparam` combination, shellcheck, PowerShell parse, the secret-generation test, script dry runs, `test_infra_bicep.py`, `test_azure_smoke.py` | none, and no secrets are referenced |
| Manual dispatch, `mode=what-if` | `offline`, then `azd provision --preview` | OIDC, `azure-deploy` environment |
| Manual dispatch, `mode=deploy-and-test` | `offline`, deploy, full `smoke.sh`, then `azure-down.sh` in an `always()` step and an assertion that the resource group and any soft-deleted Key Vault are gone | OIDC, `azure-deploy` environment |

There is **no schedule** and none may be added: a deployment spends money (a CI deploy-and-test run is a few dollars). The `azure-deploy` environment needs required reviewers and the variables `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` (an app registration with a federated credential for `environment:azure-deploy`, Owner on a dedicated test subscription; no client secret). The deployed `image_tag` must be a published tag from the pipeline above (`vX.Y.Z` or `sha-<7>`), never `latest` or `main`: cut or pick the release first, then dispatch. The dispatch jobs have never run against a real subscription.

## Related

- [Configuration](configuration.md) — where settings come from
- [Deployment](deployment.md) — running the stack
- [Azure deployment](azure-deployment.md) — what the Azure workflow deploys
