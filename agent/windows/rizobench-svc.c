/* rizobench-svc: Windows service host for the BenchLab agent (the systemd unit's equivalent).
 *
 * Runs  <release>\python\python.exe -I -m rizobench_agent run  inside a kill-on-close Job Object, so stopping or
 * crashing the service can never leave the agent or a benchmark running. Behaviour mirrors rizobench-agent.service:
 *   - restart on failure with back-off (2 s doubling to 60 s; reset after 5 minutes of healthy running);
 *   - agent exit code 3 (credential revoked) is a permanent stop, like RestartPreventExitStatus=3;
 *   - SCM stop/shutdown signals a named event the agent watches (graceful: a running job is reported interrupted),
 *     then after a grace period the job is terminated.
 * Paths derive from this executable's location (<release>\bin\rizobench-svc.exe), never from the registry or PATH.
 * The agent's stdout/stderr go to %ProgramData%\RizoBench\state\logs\agent.log (one previous file kept).
 *
 *   rizobench-svc.exe            started by the Service Control Manager (service name RizoBenchAgent)
 *   rizobench-svc.exe --console  foreground, Ctrl+C to stop (testing)
 *
 * Build: x86_64-w64-mingw32-gcc -O2 -municode -Wall -Wextra -static -o rizobench-svc.exe rizobench-svc.c
 */
#include <windows.h>
#include <stdio.h>
#include <wchar.h>

#define SVC_NAME L"RizoBenchAgent"
#define EXIT_REVOKED 3
/* Longer than the agent's idle long-poll (wait=25 s, rizobench_agent/__main__.py), which it finishes before it sees the
 * stop event: an idle agent always stops gracefully instead of having its job terminated at the boundary. */
#define STOP_GRACE_MS 40000
#define HEALTHY_MS (5 * 60 * 1000)
#define LOG_ROTATE_BYTES (10 * 1024 * 1024)

static SERVICE_STATUS_HANDLE g_status_h;
static SERVICE_STATUS g_status;
static HANDLE g_stop;               /* set by SCM stop/shutdown or Ctrl+C */
static HANDLE g_agent_stop;         /* named event the agent watches */
static wchar_t g_event_name[64];
static wchar_t g_root[MAX_PATH], g_state[MAX_PATH], g_logdir[MAX_PATH];
static FILE *g_svclog;
static int g_console;

static void slog(const wchar_t *fmt, ...) {
    SYSTEMTIME t;
    va_list ap;
    GetLocalTime(&t);
    FILE *f = g_svclog ? g_svclog : stderr;
    fwprintf(f, L"%04u-%02u-%02u %02u:%02u:%02u rizobench-svc: ", t.wYear, t.wMonth, t.wDay, t.wHour, t.wMinute, t.wSecond);
    va_start(ap, fmt);
    vfwprintf(f, fmt, ap);
    va_end(ap);
    fputwc(L'\n', f);
    fflush(f);
}

static void report(DWORD state, DWORD exit_code, DWORD specific, DWORD wait_hint) {
    if (g_console) return;
    static DWORD checkpoint = 1;
    g_status.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
    g_status.dwCurrentState = state;
    g_status.dwControlsAccepted = state == SERVICE_START_PENDING ? 0 : SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN;
    g_status.dwWin32ExitCode = exit_code;
    g_status.dwServiceSpecificExitCode = specific;
    g_status.dwWaitHint = wait_hint;
    g_status.dwCheckPoint = (state == SERVICE_RUNNING || state == SERVICE_STOPPED) ? 0 : checkpoint++;
    SetServiceStatus(g_status_h, &g_status);
}

static DWORD WINAPI ctrl_handler(DWORD ctrl, DWORD type, LPVOID data, LPVOID ctx) {
    (void)type; (void)data; (void)ctx;
    if (ctrl == SERVICE_CONTROL_STOP || ctrl == SERVICE_CONTROL_SHUTDOWN) {
        report(SERVICE_STOP_PENDING, NO_ERROR, 0, STOP_GRACE_MS + 5000);
        SetEvent(g_stop);
        return NO_ERROR;
    }
    return ctrl == SERVICE_CONTROL_INTERROGATE ? NO_ERROR : ERROR_CALL_NOT_IMPLEMENTED;
}

static BOOL WINAPI console_handler(DWORD type) {
    (void)type;
    SetEvent(g_stop);
    return TRUE;
}

/* <release>\bin\rizobench-svc.exe -> g_root = <release> */
static int derive_paths(void) {
    wchar_t exe[MAX_PATH], *p;
    DWORD n = GetModuleFileNameW(NULL, exe, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return 0;
    for (int i = 0; i < 2; i++) {
        p = wcsrchr(exe, L'\\');
        if (!p) return 0;
        *p = 0;
    }
    wcscpy(g_root, exe);
    wchar_t pd[MAX_PATH];
    n = GetEnvironmentVariableW(L"ProgramData", pd, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) wcscpy(pd, L"C:\\ProgramData");
    if (_snwprintf(g_state, MAX_PATH, L"%ls\\RizoBench\\state", pd) < 0) return 0;
    if (_snwprintf(g_logdir, MAX_PATH, L"%ls\\logs", g_state) < 0) return 0;
    CreateDirectoryW(g_logdir, NULL);
    return 1;
}

static void rotate(const wchar_t *path) {
    WIN32_FILE_ATTRIBUTE_DATA a;
    if (GetFileAttributesExW(path, GetFileExInfoStandard, &a) && (a.nFileSizeHigh || a.nFileSizeLow > LOG_ROTATE_BYTES)) {
        wchar_t old[MAX_PATH];
        _snwprintf(old, MAX_PATH, L"%ls.1", path);
        MoveFileExW(path, old, MOVEFILE_REPLACE_EXISTING);
    }
}

static HANDLE open_agent_log(void) {
    wchar_t path[MAX_PATH];
    _snwprintf(path, MAX_PATH, L"%ls\\agent.log", g_logdir);
    rotate(path);
    SECURITY_ATTRIBUTES sa = {sizeof sa, NULL, TRUE};          /* inheritable: becomes the child's stdout/stderr */
    HANDLE h = CreateFileW(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_DELETE, &sa, OPEN_ALWAYS,
                           FILE_ATTRIBUTE_NORMAL, NULL);
    return h;
}

static HANDLE make_job(void) {
    HANDLE job = CreateJobObjectW(NULL, NULL);
    if (!job) return NULL;
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION li;
    ZeroMemory(&li, sizeof li);
    li.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION;
    if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, &li, sizeof li)) {
        CloseHandle(job);
        return NULL;
    }
    return job;
}

/* Start the agent suspended, place it in the job, resume. Only the log handle is inherited. */
static HANDLE start_agent(HANDLE job, HANDLE log) {
    wchar_t py[MAX_PATH], cmd[2 * MAX_PATH], bin[MAX_PATH];
    _snwprintf(py, MAX_PATH, L"%ls\\python\\python.exe", g_root);
    _snwprintf(cmd, 2 * MAX_PATH, L"\"%ls\" -I -m rizobench_agent run", py);
    _snwprintf(bin, MAX_PATH, L"%ls\\bin", g_root);
    SetEnvironmentVariableW(L"RIZOBENCH_STOP_EVENT", g_event_name);
    SetEnvironmentVariableW(L"RIZOBENCH_BIN", bin);
    SetEnvironmentVariableW(L"PYTHONUNBUFFERED", L"1");
    SetEnvironmentVariableW(L"PYTHONIOENCODING", L"utf-8");

    SIZE_T sz = 0;
    InitializeProcThreadAttributeList(NULL, 1, 0, &sz);
    LPPROC_THREAD_ATTRIBUTE_LIST attrs = HeapAlloc(GetProcessHeap(), 0, sz);
    if (!attrs || !InitializeProcThreadAttributeList(attrs, 1, 0, &sz)) return NULL;
    HANDLE inherit[1] = {log};
    UpdateProcThreadAttribute(attrs, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, inherit, sizeof inherit, NULL, NULL);

    STARTUPINFOEXW si;
    ZeroMemory(&si, sizeof si);
    si.StartupInfo.cb = sizeof si;
    si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    si.StartupInfo.hStdInput = NULL;
    si.StartupInfo.hStdOutput = log;
    si.StartupInfo.hStdError = log;
    si.lpAttributeList = attrs;
    PROCESS_INFORMATION pi;
    BOOL ok = CreateProcessW(py, cmd, NULL, NULL, TRUE,
                             CREATE_SUSPENDED | CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
                             NULL, g_state, &si.StartupInfo, &pi);
    DeleteProcThreadAttributeList(attrs);
    HeapFree(GetProcessHeap(), 0, attrs);
    if (!ok) {
        slog(L"cannot start %ls (error %lu)", py, GetLastError());
        return NULL;
    }
    if (!AssignProcessToJobObject(job, pi.hProcess)) {
        slog(L"cannot assign the agent to its job (error %lu); not starting it", GetLastError());
        TerminateProcess(pi.hProcess, 1);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        return NULL;
    }
    ResumeThread(pi.hThread);
    CloseHandle(pi.hThread);
    slog(L"agent started (pid %lu)", pi.dwProcessId);
    return pi.hProcess;
}

/* Returns the service exit status: 0 normal stop, EXIT_REVOKED permanent stop. */
static DWORD supervise(void) {
    DWORD backoff = 2000, result = 0;
    for (;;) {
        HANDLE job = make_job(), log = open_agent_log();
        HANDLE proc = (job && log != INVALID_HANDLE_VALUE) ? start_agent(job, log) : NULL;
        ULONGLONG started = GetTickCount64();
        if (proc) {
            report(SERVICE_RUNNING, NO_ERROR, 0, 0);
            HANDLE waits[2] = {proc, g_stop};
            DWORD w = WaitForMultipleObjects(2, waits, FALSE, INFINITE);
            if (w == WAIT_OBJECT_0 + 1) {                    /* stop requested: graceful, then the job */
                SetEvent(g_agent_stop);
                if (WaitForSingleObject(proc, STOP_GRACE_MS) == WAIT_TIMEOUT) {
                    slog(L"agent did not stop within %d s; terminating its job", STOP_GRACE_MS / 1000);
                    TerminateJobObject(job, 1);
                    WaitForSingleObject(proc, 5000);
                }
                slog(L"service stopping");
                CloseHandle(proc);
                CloseHandle(job);
                CloseHandle(log);
                return 0;
            }
            DWORD code = 1;
            GetExitCodeProcess(proc, &code);
            CloseHandle(proc);
            TerminateJobObject(job, 1);                       /* nothing the agent started may outlive it */
            if (code == EXIT_REVOKED) {
                slog(L"agent exited %d (credential revoked): staying stopped until re-enrolled", EXIT_REVOKED);
                result = EXIT_REVOKED;
            } else {
                slog(L"agent exited with code %lu", code);
            }
        }
        if (job) CloseHandle(job);
        if (log != INVALID_HANDLE_VALUE) CloseHandle(log);
        if (result == EXIT_REVOKED) return result;
        if (GetTickCount64() - started > HEALTHY_MS) backoff = 2000;
        slog(L"restarting in %lu s", backoff / 1000);
        if (WaitForSingleObject(g_stop, backoff) == WAIT_OBJECT_0) return 0;
        backoff = backoff * 2 > 60000 ? 60000 : backoff * 2;
    }
}

static int setup(void) {
    if (!derive_paths()) return 0;
    wchar_t path[MAX_PATH];
    _snwprintf(path, MAX_PATH, L"%ls\\service.log", g_logdir);
    rotate(path);
    if (!g_console) g_svclog = _wfopen(path, L"a, ccs=UTF-8");
    g_stop = CreateEventW(NULL, TRUE, FALSE, NULL);
    _snwprintf(g_event_name, 64, L"Local\\RizoBenchAgentStop-%lu", GetCurrentProcessId());
    g_agent_stop = CreateEventW(NULL, TRUE, FALSE, g_event_name);
    return g_stop && g_agent_stop;
}

static void WINAPI service_main(DWORD argc, LPWSTR *argv) {
    (void)argc; (void)argv;
    g_status_h = RegisterServiceCtrlHandlerExW(SVC_NAME, ctrl_handler, NULL);
    if (!g_status_h) return;
    report(SERVICE_START_PENDING, NO_ERROR, 0, 10000);
    if (!setup()) {
        report(SERVICE_STOPPED, ERROR_PATH_NOT_FOUND, 0, 0);
        return;
    }
    slog(L"service starting (release %ls)", g_root);
    DWORD r = supervise();
    if (r == EXIT_REVOKED)
        report(SERVICE_STOPPED, ERROR_SERVICE_SPECIFIC_ERROR, EXIT_REVOKED, 0);
    else
        report(SERVICE_STOPPED, NO_ERROR, 0, 0);
}

int wmain(int argc, wchar_t **argv) {
    if (argc > 1 && wcscmp(argv[1], L"--console") == 0) {
        g_console = 1;
        if (!setup()) {
            fwprintf(stderr, L"rizobench-svc: cannot resolve paths\n");
            return 2;
        }
        SetConsoleCtrlHandler(console_handler, TRUE);
        slog(L"console mode (release %ls); Ctrl+C stops", g_root);
        return (int)supervise();
    }
    SERVICE_TABLE_ENTRYW table[] = {{(LPWSTR)SVC_NAME, service_main}, {NULL, NULL}};
    if (!StartServiceCtrlDispatcherW(table)) {
        DWORD e = GetLastError();
        if (e == ERROR_FAILED_SERVICE_CONTROLLER_CONNECT)
            fwprintf(stderr, L"rizobench-svc: this is a Windows service (RizoBenchAgent); use --console to run it in the foreground\n");
        return (int)e;
    }
    return 0;
}
