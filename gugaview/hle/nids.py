"""PS3 import NIDs: first 4 bytes (little-endian) of SHA1(name + suffix)."""
import hashlib

SUFFIX = bytes.fromhex("6759659904250490566427499489741A")


def nid(name: str) -> int:
    return int.from_bytes(hashlib.sha1(name.encode() + SUFFIX).digest()[:4], "little")


LIBRARIES = {
    "sysPrxForUser": """sys_ppu_thread_create sys_ppu_thread_exit sys_ppu_thread_get_id sys_ppu_thread_once
        sys_time_get_system_time sys_process_exit sys_prx_load_module sys_prx_start_module sys_prx_stop_module
        sys_prx_unload_module sys_prx_get_module_list sys_prx_get_module_id_by_name sys_prx_get_module_id_by_address
        sys_prx_get_my_module_id sys_prx_get_module_info sys_prx_register_library sys_prx_exitspawn_with_level
        sys_lwmutex_create sys_lwmutex_destroy sys_lwmutex_lock sys_lwmutex_unlock sys_lwmutex_trylock
        sys_lwcond_create sys_lwcond_destroy sys_lwcond_signal sys_lwcond_signal_all sys_lwcond_wait
        _sys_malloc _sys_free _sys_memalign _sys_memset _sys_memcpy _sys_memcmp _sys_memchr _sys_memmove
        _sys_strlen _sys_strcmp _sys_strncmp _sys_strcpy _sys_strncpy _sys_strcat _sys_strncat _sys_strchr
        _sys_strrchr _sys_sprintf _sys_snprintf _sys_vsprintf _sys_vsnprintf _sys_printf _sys_toupper _sys_tolower
        _sys_qsort _sys_heap_create_heap _sys_heap_malloc _sys_heap_free _sys_heap_memalign sys_get_random_number
        sys_spinlock_initialize sys_spinlock_lock sys_spinlock_unlock sys_spinlock_trylock sys_process_is_stack
        console_write console_putc sys_game_process_exitspawn sys_game_process_exitspawn2 sys_initialize_tls""",
    "sys_io": """cellPadInit cellPadEnd cellPadClearBuf cellPadGetData cellPadGetDataExtra cellPadGetInfo cellPadGetInfo2
        cellPadSetPortSetting cellPadSetPressMode cellPadSetSensorMode cellPadGetCapabilityInfo cellPadSetActDirect
        cellPadGetRawData cellPadPeriphGetInfo cellKbInit cellKbEnd cellKbRead cellKbGetInfo cellMouseInit
        cellMouseEnd cellMouseGetData cellMouseGetInfo""",
    "cellSysutil": """cellSysutilCheckCallback cellSysutilRegisterCallback cellSysutilUnregisterCallback
        cellSysutilGetSystemParamInt cellSysutilGetSystemParamString cellMsgDialogOpen2 cellMsgDialogOpen
        cellMsgDialogClose cellMsgDialogAbort cellMsgDialogProgressBarSetMsg cellMsgDialogProgressBarInc
        cellMsgDialogProgressBarReset cellMsgDialogOpenErrorCode cellOskDialogLoadAsync cellOskDialogUnloadAsync
        cellOskDialogGetSize cellOskDialogSetKeyLayoutOption cellOskDialogSetLayoutMode cellOskDialogAbort
        cellOskDialogGetInputText cellOskDialogAddSupportLanguage cellVideoOutGetState cellVideoOutGetResolution
        cellVideoOutConfigure cellAudioOutGetState cellScreenShotEnable cellScreenShotDisable""",
    "sys_fs": """cellFsOpen cellFsRead cellFsWrite cellFsClose cellFsOpendir cellFsReaddir cellFsClosedir cellFsStat
        cellFsFstat cellFsMkdir cellFsRename cellFsRmdir cellFsUnlink cellFsLseek cellFsFsync cellFsTruncate
        cellFsFtruncate cellFsUtime cellFsGetFreeSize cellFsChmod cellFsGetDirectoryEntries cellFsReadWithOffset
        cellFsWriteWithOffset""",
    "sys_net": """accept bind connect gethostbyaddr gethostbyname getpeername getsockname getsockopt inet_addr inet_aton
        inet_ntoa inet_ntop inet_pton listen recv recvfrom recvmsg send sendmsg sendto setsockopt shutdown socket
        socketclose socketpoll socketselect sys_net_initialize_network_ex sys_net_finalize_network
        _sys_net_errno_loc""",
    "sceNp": """sceNpInit sceNpTerm sceNpManagerGetNpId sceNpManagerGetOnlineName sceNpManagerGetStatus
        sceNpManagerGetOnlineId sceNpManagerRegisterCallback sceNpManagerUnregisterCallback
        sceNpManagerGetAccountRegion sceNpManagerGetAccountAge sceNpManagerGetTicket sceNpManagerRequestTicket
        sceNpBasicSendMessageGui sceNpBasicGetFriendListEntryCount sceNpBasicGetFriendListEntry sceNpUtilCmpNpId
        sceNpDrmIsAvailable sceNpDrmIsAvailable2 sceNpDrmVerifyUpgradeLicense""",
    "cellNetCtl": "cellNetCtlInit cellNetCtlTerm cellNetCtlGetInfo cellNetCtlGetState",
    "cellSysmodule": """cellSysmoduleLoadModule cellSysmoduleUnloadModule cellSysmoduleIsLoaded cellSysmoduleInitialize
        cellSysmoduleFinalize""",
    "cellGcmSys": """cellGcmGetConfiguration cellGcmGetCurrentField cellGcmSetFlipMode cellGcmGetFlipStatus
        cellGcmGetTiledPitchSize cellGcmAddressToOffset""",
    "sysutil_userinfo": "cellUserInfoGetStat cellUserInfoGetList",
}

NAMES = {}
for _lib, _names in LIBRARIES.items():
    for _n in _names.split():
        NAMES[nid(_n)] = _n


def name_of(n: int, library: str = "") -> str:
    return NAMES.get(n, f"{library + ':' if library else ''}{n:#010x}")
