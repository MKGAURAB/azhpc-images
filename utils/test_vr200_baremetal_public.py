#!/usr/bin/env python3
"""Exercise the baremetal_3p VR200 public-source install paths with mocked tools."""
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]

STUBS = r'''
source "$REAL_UTILS"
_log() { local name=$1; shift; printf '%s' "$name"; printf ' <%s>' "$@"; printf '\n'; } >> "$TEST_LOG"
apt() { _log apt "$@"; }
apt-get() { _log apt-get "$@"; }
apt-mark() { _log apt-mark "$@"; }
curl() { _log curl "$@"; }
gpg() { _log gpg "$@"; cat > /dev/null; }
chmod() { _log chmod "$@"; }
sudo() { _log sudo "$@"; }
dpkg() { if [[ "$1" == --print-architecture ]]; then echo arm64; else _log dpkg "$@"; fi; }
git() { _log git "$@"; if [[ "$1" == clone ]]; then local url="${@: -1}"; mkdir -p "$(basename "$url" .git)"; fi; }
make() { _log make "$@"; }
mv() { _log mv "$@"; }
module() { :; }
tar() { _log tar "$@"; }
sha256sum() { cat > /dev/null; }
verify_checksum() { _log verify_checksum "$@"; }
download_and_verify() { _log download_and_verify "$@"; }
write_component_version() { :; }
write_repo_source_info() { _log write_repo_source_info "$@"; }
configure_cuda_online_repo() { _log source "$@"; }
'''


class VR200BaremetalPublicTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="vr200-bm3p-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.log = self.root / "calls.log"
        self.log.write_text("")
        (self.root / "utilities.sh").write_text(STUBS)
        (self.root / "etc/apt/sources.list.d").mkdir(parents=True)
        (self.root / "etc/apt/preferences.d").mkdir(parents=True)
        (self.root / "etc/default").mkdir(parents=True)
        (self.root / "etc/default/useradd").write_text("SHELL=/bin/sh\n")
        (self.root / "etc/os-release").write_text("VERSION_CODENAME=resolute\n")
        (self.root / "etc/profile.d").mkdir(parents=True)
        (self.root / "etc/profile.d/modules.sh").write_text("")
        components = self.root / "components"
        components.mkdir()
        for name in ("install_microsoft_tls_root_g2.sh", "install_hyperv_kvp.sh",
                     "copy_kvp_client.sh", "copy_torset_tool.sh"):
            stub = components / name
            stub.write_text(f'#!/bin/bash\necho "component {name}" >> "$TEST_LOG"\n')
            stub.chmod(0o755)
        self.env = dict(os.environ, TOP_DIR=str(self.root), UTILS_DIR=str(self.root),
                        COMPONENT_DIR=str(components), REAL_UTILS=str(REPO / "utils/utilities.sh"),
                        DISTRIBUTION="ubuntu26.04", ARCHITECTURE="aarch64", ARCHITECTURE_DISTRO="arm64",
                        GPU="NVIDIA", SKU="VR200", TARGET_NODE_TYPE="baremetal_3p",
                        COMPONENT_VERSIONS=(REPO / "versions.json").read_text(), TEST_LOG=str(self.log))
        self.env.pop("AZHPC_APT_REPOS_PRECONFIGURED", None)

    def rooted(self, source):
        return re.sub(r"(?<![\w.$])/etc(?=/)", str(self.root) + "/etc", source)

    def run_script(self, source, prelude=True):
        script = self.root / "script.sh"
        script.write_text(('set -e\nsource "$UTILS_DIR/utilities.sh"\n' if prelude else "") + source)
        result = subprocess.run(["bash", str(script)], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.log.read_text()

    def component(self, name):
        return (REPO / name).read_text()

    def test_cuda_repositories_use_public_network_repo_without_local_repos(self):
        calls = self.run_script(self.component("components/configure_nvidia_repositories.sh"), prelude=False)
        self.assertIn("source <ubuntu2604> <sbsa> <public>", calls)
        self.assertNotIn("internal_bits", calls)

    def test_preconfigured_sources_skip_online_cuda_repo(self):
        self.env["AZHPC_APT_REPOS_PRECONFIGURED"] = "1"
        calls = self.run_script(self.component("components/configure_nvidia_repositories.sh"), prelude=False)
        self.assertNotIn("source <", calls)
        self.assertNotIn("internal_bits", calls)

    def doca_source(self):
        source = self.rooted(self.component("components/install_doca.sh"))
        head = source[:source.index("configure_mlnx_ofa_kernel_dkms_dpll_patch() {")]
        body = source[source.index('if [[ $DISTRIBUTION == *"ubuntu"* ]]; then'):]
        body = body[:body.index('elif [[ $DISTRIBUTION == "azurelinux3.0" ]]; then')] + "fi\n"
        head = head.replace("set -ex", "set -e").replace("source ${UTILS_DIR}/utilities.sh", "")
        return 'check_dkms_status() { :; }\n' + head + body

    def test_doca_public_repo_installs_exact_doca_ofed_from_public_apt(self):
        calls = self.run_script(self.doca_source())
        listing = (self.root / "etc/apt/sources.list.d/doca-public.list").read_text()
        self.assertIn("https://linux.mellanox.com/public/repo/doca/3.3.3-036000/ubuntu26.04/arm64-sbsa/ ./", listing)
        self.assertIn("https://linux.mellanox.com/public/repo/doca/3.3.3-036000/ubuntu26.04/arm64-sbsa/doca_keyring.gpg>", calls)
        self.assertIn("/etc/apt/keyrings/doca-public.gpg]", listing)
        self.assertIn("apt-get <-y> <install> <doca-ofed=3.3.3-036000>", calls)
        self.assertNotIn("internal_bits", calls)
        self.assertNotIn("verify_checksum", calls)

    def test_doca_public_repo_with_preconfigured_sources_adds_no_list(self):
        self.env["AZHPC_APT_REPOS_PRECONFIGURED"] = "1"
        calls = self.run_script(self.doca_source())
        self.assertFalse((self.root / "etc/apt/sources.list.d/doca-public.list").exists())
        self.assertNotIn("curl", calls)
        self.assertIn("apt-get <-y> <install> <doca-ofed=3.3.3-036000>", calls)

    def docker_source(self):
        source = self.rooted(self.component("components/install_docker.sh"))
        body = source[source.index('if [[ $DISTRIBUTION == *"ubuntu"* ]]; then'):]
        return body[:body.index('elif [[ $DISTRIBUTION == "azurelinux3.0" ]]; then')] + "fi\n"

    def test_docker_ce_installs_exact_engine_from_docker_repo(self):
        calls = self.run_script(self.docker_source())
        listing = (self.root / "etc/apt/sources.list.d/docker.list").read_text()
        self.assertEqual(listing, "deb [arch=arm64 signed-by=" + str(self.root) +
                         "/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu resolute stable\n")
        version = "5:29.7.2-1~ubuntu.26.04~resolute"
        self.assertIn(f"apt-get <install> <-y> <docker-ce={version}> <docker-ce-cli={version}> "
                      "<containerd.io> <docker-buildx-plugin>", calls)
        self.assertIn("apt-mark <hold> <docker-ce> <docker-ce-cli>", calls)
        self.assertNotIn("moby-engine", calls)

    def test_nvshmem_public_installs_pinned_debs(self):
        calls = self.run_script(self.component("components/install_nvshmem.sh"), prelude=False)
        self.assertIn("apt-get <install> <-y> <libnvshmem3-cuda-13=3.8.0-1> <libnvshmem3-dev-cuda-13=3.8.0-1>", calls)
        self.assertNotIn("internal_bits", calls)
        self.assertNotIn("tar <", calls)

    def test_driver_installs_branch_pin_before_exact_driver(self):
        source = self.component("components/install_nvidiagpudriver.sh")
        body = source[source.index('    if [[ "$DISTRIBUTION" == "ubuntu26.04" && "$SKU" == "VR200" ]]; then'):]
        body = body[:body.index("    else\n        # Pin the driver version")] + "    fi\n"
        calls = self.run_script("nvidia_metadata=$(get_component_config nvidia)\n"
                                "NVIDIA_DRIVER_VERSION=$(jq -r '.driver.version' <<< $nvidia_metadata)\n" + body)
        pin = "apt-get <install> <-y> <nvidia-driver-pinning-620=620-2ubuntu1>"
        driver = "<nvidia-dkms-open=620.70.10-1ubuntu1>"
        self.assertIn(pin, calls)
        self.assertLess(calls.index(pin), calls.index(driver))

    def test_nccl_tests_are_pinned_to_tag_and_commit(self):
        source = self.rooted(self.component("components/install_nccl.sh"))
        head = source[source.index("nccl_metadata="):source.index("cuda_metadata=")]
        body = source[source.index("# Build the nccl tests"):source.index("mv nccl-tests /opt/.")]
        calls = self.run_script(head + body)
        self.assertIn("git <clone> <--branch> <v2.22.0> <https://github.com/NVIDIA/nccl-tests.git>", calls)
        self.assertIn("git <checkout> <826b3e67e00e479cba37196806a5e310bf1adb20>", calls)
        self.assertIn("write_repo_source_info <NCCL_TESTS> <.> <--commit> <826b3e67e00e479cba37196806a5e310bf1adb20> <--ref> <v2.22.0>", calls)

    def run_install_utils(self):
        source = self.rooted(self.component("distros/ubuntu26.04/install_utils.sh"))
        return self.run_script(source.replace("set -ex", "set -e").replace("source ${UTILS_DIR}/utilities.sh", ""))

    def test_install_utils_skips_vm_only_components_on_baremetal_3p(self):
        calls = self.run_install_utils()
        for vm_only in ("packages-microsoft-prod", "walinuxagent", "cloud-init", "azcopy",
                        "install_microsoft_tls_root_g2.sh", "install_hyperv_kvp.sh",
                        "copy_kvp_client.sh", "copy_torset_tool.sh"):
            self.assertNotIn(vm_only, calls)
        self.assertIn("<build-essential>", calls)

    def test_install_utils_keeps_vm_components_on_azure_vm(self):
        self.env["TARGET_NODE_TYPE"] = "azure_vm_regular"
        calls = self.run_install_utils()
        for vm_only in ("packages-microsoft-prod", "<cloud-init>", "<walinuxagent>", "azcopy",
                        "install_hyperv_kvp.sh", "copy_torset_tool.sh"):
            self.assertIn(vm_only, calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
