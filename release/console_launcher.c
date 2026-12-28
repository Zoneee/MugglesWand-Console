/* Win32 entry point. Imports only Windows DLLs, before any application DLL loads. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>
#include "runtime-imports.h"

static WCHAR program[32768];
static WCHAR command[32768];
static const WCHAR *missing_runtime;
static WCHAR guide[1024];
static STARTUPINFOW startup;
static PROCESS_INFORMATION process;

static BOOL runtime_available(void)
{
#ifdef SIMULATE_RUNTIME_MISSING
    /* The acceptance runner has the actual system DLLs installed. */
    missing_runtime = L"MugglesWand-test-absent-runtime.dll";
    return LoadLibraryExW(missing_runtime, NULL,
                          LOAD_LIBRARY_SEARCH_SYSTEM32) != NULL;
#else
    const struct RuntimeImport *item;
    HMODULE library = NULL;
    const WCHAR *last = NULL;
    for (item = runtime_imports; item->dll; ++item) {
        if (!last || lstrcmpW(last, item->dll) != 0) {
            if (library) FreeLibrary(library);
            library = LoadLibraryExW(item->dll, NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
            if (!library) {
                missing_runtime = item->dll;
                return FALSE;
            }
            last = item->dll;
        }
        if (!GetProcAddress(library, item->name ? item->name : (LPCSTR)(ULONG_PTR)item->ordinal)) {
            missing_runtime = item->dll;
            FreeLibrary(library);
            return FALSE;
        }
    }
    if (library) FreeLibrary(library);
    return TRUE;
#endif
}

static void guide_runtime(void)
{
    lstrcpyW(guide, L"需要兼容的 Microsoft Visual C++ x64 运行库。\n");
    if (missing_runtime) {
        lstrcatW(guide, L"无法加载兼容组件：");
        lstrcatW(guide, missing_runtime);
        lstrcatW(guide, L"\n");
    }
    lstrcatW(guide,
        L"\n选择“是”以在浏览器打开微软官方下载。请手动运行下载的安装程序，"
        L"阅读条款，并在 Windows 提示时自行确认。安装完成后请重新打开 Console。\n\n"
        L"官方下载：https://aka.ms/vc14/vc_redist.x64.exe");
    if (MessageBoxW(NULL, guide, L"MugglesWand Console · Visual C++ x64",
                    MB_YESNO | MB_DEFBUTTON2 | MB_ICONINFORMATION) == IDYES) {
        if ((INT_PTR)ShellExecuteW(NULL, L"open", L"https://aka.ms/vc14/vc_redist.x64.exe",
                                  NULL, NULL, SW_SHOWNORMAL) <= 32) {
            MessageBoxW(NULL, L"请在浏览器打开 https://aka.ms/vc14/vc_redist.x64.exe",
                        L"MugglesWand Console", MB_OK | MB_ICONINFORMATION);
        }
    }
}

void WINAPI console_entry(void)
{
    DWORD length, code = 1;
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX | SEM_NOGPFAULTERRORBOX);
    if (!runtime_available()) {
        guide_runtime();
        ExitProcess(2);
    }
    length = GetModuleFileNameW(NULL, program, ARRAYSIZE(program));
    if (length && length < ARRAYSIZE(program) - 40) {
        while (length && program[length - 1] != L'\\') --length;
        lstrcpyW(program + length, L"program\\MugglesWand-Console.exe");
        lstrcpyW(command, L"\"");
        lstrcatW(command, program);
        lstrcatW(command, L"\"");
        startup.cb = sizeof(startup);
        if (CreateProcessW(program, command, NULL, NULL, FALSE, 0, NULL, NULL, &startup, &process)) {
            WaitForSingleObject(process.hProcess, INFINITE);
            GetExitCodeProcess(process.hProcess, &code);
            CloseHandle(process.hThread);
            CloseHandle(process.hProcess);
        }
    }
    if (code == 0xc0000135 || code == 0xc0000139) {
        guide_runtime();
    } else if (code) {
        MessageBoxW(NULL, L"Console 启动失败。请重新解压原 Windows ZIP 后再试。",
                    L"MugglesWand Console", MB_OK | MB_ICONERROR);
    }
    ExitProcess(code);
}
