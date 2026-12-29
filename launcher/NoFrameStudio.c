/* NoFrame Studio - native Win32 hidden tray launcher (no VBScript / console window). */
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#define WIN32_LEAN_AND_MEAN

#include <windows.h>
#include <shellapi.h>
#include <wchar.h>
#include <stdlib.h>

#define FS_PATH_CAP 32768

static int fs_file_exists(const wchar_t *path) {
    DWORD attrs;
    if (!path || !path[0]) {
        return 0;
    }
    attrs = GetFileAttributesW(path);
    return (attrs != INVALID_FILE_ATTRIBUTES) && ((attrs & FILE_ATTRIBUTE_DIRECTORY) == 0);
}

static void fs_show_error(const wchar_t *msg) {
    wchar_t no_popup[16] = {0};
    DWORD n = GetEnvironmentVariableW(L"FS_NO_POPUP", no_popup, (DWORD)(sizeof(no_popup) / sizeof(no_popup[0])));
    if (n > 0 && wcscmp(no_popup, L"1") == 0) {
        return;
    }
    MessageBoxW(NULL, msg, L"NoFrame Studio", MB_OK | MB_ICONEXCLAMATION);
}

static int fs_join_path(wchar_t *dst, size_t cap, const wchar_t *dir, const wchar_t *rel) {
    size_t dlen = wcslen(dir);
    size_t rlen = wcslen(rel);
    int need_sep = (dlen > 0 && dir[dlen - 1] != L'\\' && dir[dlen - 1] != L'/') ? 1 : 0;
    if (dlen + (size_t)need_sep + rlen + 1 > cap) {
        return 0;
    }
    wmemcpy(dst, dir, dlen);
    if (need_sep) {
        dst[dlen] = L'\\';
    }
    wmemcpy(dst + dlen + need_sep, rel, rlen + 1);
    return 1;
}

static int fs_check_deps(const wchar_t *app_dir, wchar_t *buf, size_t cap) {
    static const wchar_t *const req_files[] = {
        L".venv\\Lib\\site-packages\\pystray\\__init__.py",
        L".venv\\Lib\\site-packages\\fastapi\\__init__.py",
        L".venv\\Lib\\site-packages\\uvicorn\\__init__.py",
        L".venv\\Lib\\site-packages\\PIL\\__init__.py",
    };
    size_t i;

    if (fs_join_path(buf, cap, app_dir, L".venv\\.setup_ok") && fs_file_exists(buf)) {
        return 1;
    }
    for (i = 0; i < sizeof(req_files) / sizeof(req_files[0]); ++i) {
        if (!fs_join_path(buf, cap, app_dir, req_files[i]) || !fs_file_exists(buf)) {
            return 0;
        }
    }
    return 1;
}

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, PWSTR pCmdLine, int nCmdShow) {
    wchar_t *app_dir = NULL;
    wchar_t *py_exe = NULL;
    wchar_t *tray_py = NULL;
    wchar_t *check_buf = NULL;
    wchar_t *cmd_line = NULL;
    DWORD len;
    wchar_t *last_slash;
    int argc = 0;
    wchar_t **argv = NULL;
    int show_splash = 1;
    int i;
    int exit_code = 1;
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    size_t cmd_cap;

    (void)hInstance;
    (void)hPrevInstance;
    (void)pCmdLine;
    (void)nCmdShow;

    app_dir = (wchar_t *)calloc(FS_PATH_CAP, sizeof(wchar_t));
    py_exe = (wchar_t *)calloc(FS_PATH_CAP, sizeof(wchar_t));
    tray_py = (wchar_t *)calloc(FS_PATH_CAP, sizeof(wchar_t));
    check_buf = (wchar_t *)calloc(FS_PATH_CAP, sizeof(wchar_t));
    if (!app_dir || !py_exe || !tray_py || !check_buf) {
        fs_show_error(L"Out of memory while starting NoFrame Studio.");
        goto cleanup;
    }

    len = GetModuleFileNameW(NULL, app_dir, FS_PATH_CAP);
    if (len == 0 || len >= FS_PATH_CAP) {
        fs_show_error(L"Could not determine NoFrame Studio installation directory.");
        goto cleanup;
    }

    {
        wchar_t *bslash = wcsrchr(app_dir, L'\\');
        wchar_t *fslash = wcsrchr(app_dir, L'/');
        if (bslash && fslash) {
            last_slash = (bslash > fslash) ? bslash : fslash;
        } else {
            last_slash = bslash ? bslash : fslash;
        }
    }
    if (!last_slash) {
        fs_show_error(L"Invalid NoFrame Studio installation path.");
        goto cleanup;
    }
    if (last_slash == app_dir + 2 && app_dir[1] == L':') {
        last_slash[1] = L'\0';
    } else {
        *last_slash = L'\0';
    }

    if (!fs_join_path(py_exe, FS_PATH_CAP, app_dir, L".venv\\Scripts\\pythonw.exe") || !fs_file_exists(py_exe)) {
        fs_show_error(
            L"Virtual environment not found (.venv\\Scripts\\pythonw.exe).\n\n"
            L"Please run setup.bat first to install NoFrame Studio."
        );
        goto cleanup;
    }

    if (!fs_join_path(tray_py, FS_PATH_CAP, app_dir, L"fs_tray.py") || !fs_file_exists(tray_py)) {
        fs_show_error(
            L"Tray manager script not found (fs_tray.py).\n\n"
            L"Please verify your NoFrame Studio installation."
        );
        goto cleanup;
    }

    if (!fs_check_deps(app_dir, check_buf, FS_PATH_CAP)) {
        fs_show_error(
            L"NoFrame Studio UI dependencies are incomplete or not installed in .venv.\n\n"
            L"Please run setup.bat first to install NoFrame Studio."
        );
        goto cleanup;
    }

    argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (argv) {
        for (i = 1; i < argc; ++i) {
            if (_wcsicmp(argv[i], L"--no-splash") == 0) {
                show_splash = 0;
            } else if (_wcsicmp(argv[i], L"--splash") == 0) {
                show_splash = 1;
            }
        }
        LocalFree(argv);
        argv = NULL;
    }

    cmd_cap = wcslen(py_exe) + wcslen(tray_py) + 32;
    cmd_line = (wchar_t *)calloc(cmd_cap, sizeof(wchar_t));
    if (!cmd_line) {
        fs_show_error(L"Out of memory while building launcher command line.");
        goto cleanup;
    }

    if (show_splash) {
        _snwprintf_s(cmd_line, cmd_cap, _TRUNCATE, L"\"%s\" \"%s\" --splash", py_exe, tray_py);
    } else {
        _snwprintf_s(cmd_line, cmd_cap, _TRUNCATE, L"\"%s\" \"%s\"", py_exe, tray_py);
    }

    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));

    if (!CreateProcessW(py_exe, cmd_line, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, app_dir, &si, &pi)) {
        fs_show_error(L"Failed to launch NoFrame Studio tray process.");
        goto cleanup;
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    exit_code = 0;

cleanup:
    free(cmd_line);
    free(check_buf);
    free(tray_py);
    free(py_exe);
    free(app_dir);
    return exit_code;
}
