# SoftHier environment: source it in bash, from any directory, in every new
# shell (after `make sh-setup`, see README.md).
_sh_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
_sdk_dir="$(cd -- "$_sh_dir/../../../.." && pwd)"

# GVSoC install/ paths; SystemC and DRAMSys libraries in LD_LIBRARY_PATH
source "$_sdk_dir/sourceme_systemc.sh"

# RISC-V toolchain for the firmware
export PATH="$_sdk_dir/third_party/toolchain/install/bin:$PATH"

# DRAMSys configurations: dramsys/dramsys_configs links to the SDK's
# add_dramsyslib_patches/dramsys_configs (no library next to it, so the one
# in LD_LIBRARY_PATH is loaded)
export DRAMSYS_PATH="$_sh_dir/dramsys"

unset _sh_dir _sdk_dir
