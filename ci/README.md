# Studio CI

The root `.gitlab-ci.yml` loads `ci/gitlab-ci.yml`. Protected default-branch
pipelines build the exact commit with an OpenShift BuildConfig, verify its
Harbor digest, deploy that digest, and probe the assigned MetalLB IPv4 address
over HTTP. The dev rollout records the IP and Service UID in its artifact.
The final DNS stage verifies that the same Service still owns the address.
`AI_STUDIO_DEV_HOSTNAME` selects the name, and `AI_STUDIO_DNS_PROJECT` selects
the downstream GitLab project that creates its A record. An existing match
is a no-op, and a name pointing elsewhere stops the stage.

| Directory | Contents |
| --- | --- |
| `ci/bin/` | Build, Harbor read-back, and dev rollout commands |
| `ci/gates/` | Ruff and mypy checks for Studio-owned Python |
| `ci/inventory/` | OpenShift build and Kubernetes dev manifests |
| `ci/lib/` | Shared CI code and the toolbox subprocess helpers |

Set `CI_TOOLBOX_IMAGE` to the existing toolbox image, pinned by digest, and
`AI_STUDIO_CI_RUNNER_TAG` to its runner tag. Supply the CI runner with a
kubeconfig for OpenShift. The cluster jobs use `AI_STUDIO_KUBE_CONTEXT` to
select its context and `AI_STUDIO_DEV_NAMESPACE` to select the existing dev
namespace.

Set `AI_STUDIO_HARBOR_REPOSITORY` to the Harbor image repository.
`AI_STUDIO_NODE_IMAGE` pins the mirrored Node base by digest in the same
Harbor registry. The OpenShift build sets the Dockerfile's `NODE_IMAGE`
argument and uses its registry push Secret to pull that base.
`AI_STUDIO_HARBOR_PUSH_SECRET` and `AI_STUDIO_IMAGE_PULL_SECRET` name the
existing Kubernetes Secrets for registry push and pull.
`AI_STUDIO_HARBOR_AUTH_FILE` is a protected GitLab file variable with registry
read access for digest verification.
