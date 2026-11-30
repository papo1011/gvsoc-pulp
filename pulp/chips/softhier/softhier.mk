# Select the topology depending on the TOPOLOGY variable.
ifeq ($(TOPOLOGY),)
    ACTUAL_TOPO = softhier_2d_mesh
else ifeq ($(findstring softhier,$(TOPOLOGY)),)
    ACTUAL_TOPO = softhier_$(TOPOLOGY)
else
    ACTUAL_TOPO = $(TOPOLOGY)
endif

# The name gen_floogen_topology.py/config.py expect: ACTUAL_TOPO minus
# its "softhier_" prefix (softhier_arch_base.TOPOLOGIES key).
TOPO_NAME = $(patsubst softhier_%,%,$(ACTUAL_TOPO))

######################################################################
## 				Make Targets for SoftHier Simulator 				##
######################################################################

third_party/toolchain:
	mkdir -p third_party/toolchain
	cd third_party/toolchain && \
	wget https://github.com/pulp-platform/pulp-riscv-gnu-toolchain/releases/download/v1.0.16/v1.0.16-pulp-riscv-gcc-centos-7.tar.bz2 &&\
	tar -xvjf v1.0.16-pulp-riscv-gcc-centos-7.tar.bz2 &&\
	wget https://github.com/husterZC/gun_toolchain/releases/download/v2.0.0/toolchain.tar.xz &&\
	tar -xvf toolchain.tar.xz

empty :=
space := $(empty) $(empty)
comma := ,
# PARAMS=key=value,... overrides individual arch attributes when
# generating floogen.yml/routing.yml/C headers at sh-config time.
PARAM_FLAGS = $(foreach p,$(subst $(comma),$(space),$(PARAMS)),--param $(p))

sh-config:
	python3 pulp/pulp/chips/softhier/topologies/gen_floogen_topology.py $(TOPO_NAME) \
		pulp/pulp/chips/softhier/topologies/generated $(PARAM_FLAGS)
	python3 pulp/pulp/chips/softhier/common/utils/config.py $(TOPO_NAME) \
		pulp/pulp/chips/softhier/common/sw/runtime/include $(if $(cfg),--arch-file $(cfg)) $(PARAM_FLAGS)

sh-hw:
	$(MAKE) sh-config
	$(MAKE) TARGETS=pulp.chips.softhier.topologies.$(ACTUAL_TOPO)_target build

######################################################################
## 				Make Targets for SoftHier Software	 				##
######################################################################

sw_cmake_arg ?= ""
ifdef app
	app_path = $(abspath $(app))
	sw_cmake_arg = "-DSRC_DIR=$(app_path)"
endif

arch_cmake_arg := "-DRISCV_ARCH=rv32imafdv_zfh_zvfh"

.PHONY: sh-data

sh-data:
	python3 pulp/pulp/chips/softhier/common/sw/app_example/setup/hbm_gen.py \
		--config pulp/pulp/chips/softhier/common/sw/app_example/setup/benchmark.json \
		--output sw_build/hbm

sh-sw:
	make sh-config
	rm -rf sw_build && mkdir sw_build
	if [ -z "$(app)" ] || [ "$(app_path)" = "$(abspath pulp/pulp/chips/softhier/common/sw/app_example)" ]; then \
		$(MAKE) sh-data; \
	fi
	cd sw_build && $(CMAKE) $(sw_cmake_arg) $(arch_cmake_arg) ../pulp/pulp/chips/softhier/common/sw/ && make
	@! grep -q "ebreak" sw_build/softhier.dump || (echo "Error: 'ebreak' found in sw_build/softhier.dump" && exit 1)

sh-sw-clean:
	rm -rf sw_build

######################################################################
## 				Make Targets for Run Simulator		 				##
######################################################################

# Set SH_TRACE_ARGS= for benchmark runs that do not need verbose DMA traces.
SH_TRACE_ARGS ?= --trace='/system/cluster_0/redmule/.*' --trace='/system/cluster_0/idma.*'

SH_GVSOC = ./install/bin/gvsoc --target=pulp.chips.softhier.topologies.$(ACTUAL_TOPO)_target

# RUN_DIR=<dir> runs in its own directory: it keeps a copy of the firmware, the
# DRAMSys databases and simulation.log (also shown on the terminal).
sh-run:
ifdef RUN_DIR
	mkdir -p $(RUN_DIR)
	cp sw_build/softhier.elf $(RUN_DIR)/softhier.elf
	bash -o pipefail -c '$(SH_GVSOC) --binary $(abspath $(RUN_DIR))/softhier.elf \
		--work-dir=$(abspath $(RUN_DIR)) $(RUN_ARGS) $(SH_TRACE_ARGS) run 2>&1 \
		| tee $(RUN_DIR)/simulation.log'
else
	$(SH_GVSOC) --binary $(abspath sw_build/softhier.elf) $(RUN_ARGS) $(SH_TRACE_ARGS) run
endif

######################################################################
## 				One-time setup							 				##
######################################################################

# Python requirements (into the active Python environment), SystemC, DRAMSys
# and the RISC-V toolchain.
sh-setup:
	python3 -m pip install -r requirements.txt -r gapy/requirements.txt \
		-r core/requirements.txt -r pulp/requirements.txt
	$(MAKE) build-systemc build-dramsys third_party/toolchain

# Forward DEBUG to the top-level build, not just to make itself.
build: export DEBUG := $(DEBUG)
