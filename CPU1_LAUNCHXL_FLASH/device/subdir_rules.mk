################################################################################
# Automatically-generated file. Do not edit!
################################################################################

# Each subdirectory must supply rules for building sources it contributes
device/%.obj: ../device/%.c $(GEN_OPTS) | $(GEN_FILES) $(GEN_MISC_FILES)
	@echo 'C2000 Compiler - building file: "$<"'
	"/home/kaus/ti/ccs2110/ccs/tools/compiler/ti-cgt-c2000_22.6.1.LTS/bin/cl2000" -v28 -ml -mt --cla_support=cla2 --float_support=fpu32 --tmu_support=tmu0 -Ooff --include_path="/home/kaus/workspace/ifec26/IFEC_2026_DAB_DRIVER" --include_path="/home/kaus/ti/c2000/C2000Ware_6_00_01_00" --include_path="/home/kaus/workspace/ifec26/IFEC_2026_DAB_DRIVER/device" --include_path="/home/kaus/ti/c2000/C2000Ware_6_00_01_00/driverlib/f280013x/driverlib" --include_path="/home/kaus/ti/ccs2110/ccs/tools/compiler/ti-cgt-c2000_22.6.1.LTS/include" --define=DEBUG --define=_FLASH --define=_LAUNCHXL_F2800137 --diag_suppress=10063 --diag_warning=225 --diag_wrap=off --display_error_number --gen_func_subsections=on --abi=eabi --preproc_with_compile --preproc_dependency="device/$(basename $(<F)).d_raw" --include_path="/home/kaus/workspace/ifec26/IFEC_2026_DAB_DRIVER/CPU1_LAUNCHXL_FLASH/syscfg" --obj_directory="device" $(GEN_OPTS__FLAG) "$(shell echo $<)"
	@echo 'Finished building: "$<"'
	@echo ' '

device/%.obj: ../device/%.asm $(GEN_OPTS) | $(GEN_FILES) $(GEN_MISC_FILES)
	@echo 'C2000 Compiler - building file: "$<"'
	"/home/kaus/ti/ccs2110/ccs/tools/compiler/ti-cgt-c2000_22.6.1.LTS/bin/cl2000" -v28 -ml -mt --cla_support=cla2 --float_support=fpu32 --tmu_support=tmu0 -Ooff --include_path="/home/kaus/workspace/ifec26/IFEC_2026_DAB_DRIVER" --include_path="/home/kaus/ti/c2000/C2000Ware_6_00_01_00" --include_path="/home/kaus/workspace/ifec26/IFEC_2026_DAB_DRIVER/device" --include_path="/home/kaus/ti/c2000/C2000Ware_6_00_01_00/driverlib/f280013x/driverlib" --include_path="/home/kaus/ti/ccs2110/ccs/tools/compiler/ti-cgt-c2000_22.6.1.LTS/include" --define=DEBUG --define=_FLASH --define=_LAUNCHXL_F2800137 --diag_suppress=10063 --diag_warning=225 --diag_wrap=off --display_error_number --gen_func_subsections=on --abi=eabi --preproc_with_compile --preproc_dependency="device/$(basename $(<F)).d_raw" --include_path="/home/kaus/workspace/ifec26/IFEC_2026_DAB_DRIVER/CPU1_LAUNCHXL_FLASH/syscfg" --obj_directory="device" $(GEN_OPTS__FLAG) "$(shell echo $<)"
	@echo 'Finished building: "$<"'
	@echo ' '


