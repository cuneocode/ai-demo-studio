"""Name the Prism categories the installer puts on the VMs and images it owns.

The module has no third-party imports so that command help, which runs in a
stdlib-only interpreter, can import it. Readers:
scripts/lib/k8s/cluster_observation.py (owned-VM observation, and the import used
by scripts/lib/k8s/cluster_cleanup.py and scripts/lib/nutanix/prism_adapter.py),
scripts/vm_categories.py, which refuses to add this key to a VM because that
would make the VM look installer-owned, scripts/lib/dangling_objects.py,
which keys VMs and images to their cluster by these categories, and
scripts/lib/k8s/cluster_lifecycle.py, which deletes a dangling cluster's VMs and
images only when they carry installer_ownership(), and
scripts/lib/nutanix/prism_stuck_upload.py, which cancels only uploads of images whose
name installer_named() accepts and, in the destroy's owned-image scope, only
of images that carry installer_ownership().

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from collections.abc import Iterable
from typing import Final

INSTALLER_CLUSTER_CATEGORY: Final = "KubernetesClusterName"
# The installer tags every VM and image of one infrastructure ID with
# kubernetes-io-cluster-<infrastructure ID> = owned.
INSTALLER_OWNER_CATEGORY_PREFIX: Final = "kubernetes-io-cluster-"
INSTALLER_OWNER_VALUE: Final = "owned"
# The installer names every VM and image of one infrastructure ID
# <infrastructure ID>-<role>, for example lab-a-957ch-bootstrap-ign.iso.
INSTALLER_NAME_SEPARATOR: Final = "-"


def installer_named(name: str | None, infrastructure_id: str) -> bool:
    """Report whether a Prism name is one the installer gives this infrastructure.

    Example: "lab-a-957ch-rhcos" is named for "lab-a-957ch"; "lab-a-957chx" and
    None are not.

    :param name: Prism entity name, or None when Prism omitted it.
    :param infrastructure_id: Installer infrastructure ID.
    :returns: True when the name starts with the ID and the separator.
    """
    return name is not None and name.startswith(
        infrastructure_id + INSTALLER_NAME_SEPARATOR
    )


def installer_ownership(infrastructure_id: str) -> tuple[tuple[str, str], ...]:
    """Return the category pair the installer puts on its VMs and images.

    Example: "lab-a-957ch" returns
    (("kubernetes-io-cluster-lab-a-957ch", "owned"),).

    :param infrastructure_id: Installer infrastructure ID.
    :returns: The ownership pairs an installer-owned entity carries.
    """
    return (
        (INSTALLER_OWNER_CATEGORY_PREFIX + infrastructure_id, INSTALLER_OWNER_VALUE),
    )


def uses_installer_category(pairs: Iterable[tuple[str, str]]) -> bool:
    """Report whether any requested category pair uses the installer's key.

    Example: [("Environment", "lab"), ("KubernetesClusterName", "dev-a")]
    returns True. Callers refuse such a request in their own error channel.

    :param pairs: Requested (key, value) category pairs.
    :returns: True when a key equals INSTALLER_CLUSTER_CATEGORY.
    """
    return any(key == INSTALLER_CLUSTER_CATEGORY for key, _ in pairs)
