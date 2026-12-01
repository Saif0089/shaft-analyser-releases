//go:build windows

// wincon: a program run as the desktop shortcut runs it, in a console window of its own, watched as a person would
// watch it (release CI scenarios, Windows; built on the runner with `go build -o wincon.exe wincon.go`).
//
//	wincon [-out FILE] [-within S] [-quickedit] STEP... -- PROGRAM [ARG...]
//
// The program's input and output are the console (so it waits for Enter there, and lingers, as in a window opened from
// the desktop); the steps are done in order:
//
//	expect:REGEX   until the window's text matches REGEX (at most -within seconds, default 240)
//	alive:S        the program is still running S seconds later (it keeps its window)
//	enter          types Enter in the window, as a person does
//	exit:S         the program has ended within S seconds (exit=<code> is printed)
//	exit?:S        the same, but a program still running then is no failure
//
// -quickedit turns the window's QuickEdit on before the program starts (as a new window has it): its input mode is
// printed then (mode_before), when the first expect matches (mode_running) and once the program has ended
// (mode_after). A program still running after the steps is ended with everything it started (taskkill /T /F).
// It prints what it saw: one line per step, key=value lines, then the window's text between "----- window -----" and
// "----- end -----" (also written to -out). Exit status: 0 when every step held, 1 when one did not (its line starts
// "FAILED:"), 2 on a usage or system error.
package main

import (
	"flag"
	"fmt"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf16"
	"unsafe"
)

var (
	k32                          = syscall.NewLazyDLL("kernel32.dll")
	pFreeConsole                 = k32.NewProc("FreeConsole")
	pAllocConsole                = k32.NewProc("AllocConsole")
	pSetConsoleMode              = k32.NewProc("SetConsoleMode")
	pSetConsoleCtrlHandler       = k32.NewProc("SetConsoleCtrlHandler")
	pGetConsoleScreenBufferInfo  = k32.NewProc("GetConsoleScreenBufferInfo")
	pSetConsoleScreenBufferSize  = k32.NewProc("SetConsoleScreenBufferSize")
	pReadConsoleOutputCharacterW = k32.NewProc("ReadConsoleOutputCharacterW")
	pWriteConsoleInputW          = k32.NewProc("WriteConsoleInputW")
	pSetHandleInformation        = k32.NewProc("SetHandleInformation")
)

const (
	quickEdit     = 0x0040 // ENABLE_QUICK_EDIT_MODE
	extendedFlags = 0x0080 // ENABLE_EXTENDED_FLAGS
	newWindowMode = 0x1f7  // processed, line, echo, mouse, insert, QuickEdit, extended flags, auto position
)

func die(f string, a ...any) {
	fmt.Printf("wincon: "+f+"\n", a...)
	os.Exit(2)
}

type coord struct{ X, Y int16 }

type screenInfo struct {
	Size, Cursor coord
	Attributes   uint16
	Window       [4]int16
	MaxWindow    coord
}

type keyRecord struct {
	EventType uint16
	_         uint16
	KeyDown   int32
	Repeat    uint16
	Key       uint16
	Scan      uint16
	Char      uint16
	Control   uint32
}

type console struct{ in, out syscall.Handle }

// openCon opens the console's input or screen, inheritable: they are the program's standard handles.
func openCon(name string) syscall.Handle {
	p, _ := syscall.UTF16PtrFromString(name)
	sa := &syscall.SecurityAttributes{InheritHandle: 1}
	sa.Length = uint32(unsafe.Sizeof(*sa))
	h, err := syscall.CreateFile(p, syscall.GENERIC_READ|syscall.GENERIC_WRITE, syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE,
		sa, syscall.OPEN_EXISTING, 0, 0)
	if err != nil {
		die("%s: %v", name, err)
	}
	return h
}

func (c console) mode() string {
	var m uint32
	if err := syscall.GetConsoleMode(c.in, &m); err != nil {
		return "unreadable(" + err.Error() + ")"
	}
	return fmt.Sprintf("0x%x quickedit=%d", m, map[bool]int{false: 0, true: 1}[m&quickEdit != 0])
}

// text is what the window shows, a line per row up to the cursor (the buffer is made wide: a line is never wrapped).
func (c console) text() string {
	var info screenInfo
	if r, _, _ := pGetConsoleScreenBufferInfo.Call(uintptr(c.out), uintptr(unsafe.Pointer(&info))); r == 0 {
		return ""
	}
	w, rows := int(info.Size.X), int(info.Cursor.Y)+1
	if w <= 0 || rows <= 0 {
		return ""
	}
	buf := make([]uint16, w*rows)
	var n uint32
	if r, _, _ := pReadConsoleOutputCharacterW.Call(uintptr(c.out), uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)), 0,
		uintptr(unsafe.Pointer(&n))); r == 0 {
		return ""
	}
	var lines []string
	for r := 0; r < rows && r*w < int(n); r++ {
		end := min((r+1)*w, int(n))
		lines = append(lines, strings.TrimRight(string(utf16.Decode(buf[r*w:end])), " "))
	}
	return strings.TrimRight(strings.Join(lines, "\n"), "\n")
}

func (c console) enter() error {
	keys := []keyRecord{
		{EventType: 1, KeyDown: 1, Repeat: 1, Key: 0x0d, Scan: 0x1c, Char: '\r'},
		{EventType: 1, KeyDown: 0, Repeat: 1, Key: 0x0d, Scan: 0x1c, Char: '\r'},
	}
	var n uint32
	if r, _, err := pWriteConsoleInputW.Call(uintptr(c.in), uintptr(unsafe.Pointer(&keys[0])), uintptr(len(keys)),
		uintptr(unsafe.Pointer(&n))); r == 0 || n != uint32(len(keys)) {
		return fmt.Errorf("WriteConsoleInput: %v (%d of %d keys)", err, n, len(keys))
	}
	return nil
}

type proc struct {
	h   syscall.Handle
	pid uint32
}

// ended: the exit code once the program has ended within d.
func (p proc) ended(d time.Duration) (int, bool) {
	ms := uint32(d / time.Millisecond)
	if ev, _ := syscall.WaitForSingleObject(p.h, ms); ev != syscall.WAIT_OBJECT_0 {
		return 0, false
	}
	var code uint32
	_ = syscall.GetExitCodeProcess(p.h, &code)
	return int(code), true
}

func main() {
	out := flag.String("out", "", "write the window's text to this file too")
	within := flag.Int("within", 240, "seconds an expect waits")
	qe := flag.Bool("quickedit", false, "turn the window's QuickEdit on first and report its mode")
	flag.Parse()
	args := flag.Args()
	sep := -1
	for i, a := range args {
		if a == "--" {
			sep = i
			break
		}
	}
	if sep < 0 || sep == len(args)-1 {
		die("usage: wincon [-out FILE] [-within S] [-quickedit] STEP... -- PROGRAM [ARG...]")
	}
	steps, argv := args[:sep], args[sep+1:]

	// this program's own standard handles (the runner's pipes) are not given to the program, which gets the console
	for _, f := range []*os.File{os.Stdin, os.Stdout, os.Stderr} {
		_, _, _ = pSetHandleInformation.Call(f.Fd(), 1, 0) // HANDLE_FLAG_INHERIT off
	}
	_, _, _ = pFreeConsole.Call()
	if r, _, err := pAllocConsole.Call(); r == 0 {
		die("AllocConsole: %v", err)
	}
	c := console{in: openCon("CONIN$"), out: openCon("CONOUT$")}
	_, _, _ = pSetConsoleScreenBufferSize.Call(uintptr(c.out), uintptr(uint32(1000)|uint32(3000)<<16))
	// the program handles Ctrl+C as in a window of its own (not ignored because the runner started this in a group)
	_, _, _ = pSetConsoleCtrlHandler.Call(0, 0)
	if *qe {
		if r, _, err := pSetConsoleMode.Call(uintptr(c.in), newWindowMode); r == 0 {
			die("SetConsoleMode: %v", err)
		}
		fmt.Printf("mode_before=%s\n", c.mode())
	}

	var cl []string
	for _, a := range argv {
		cl = append(cl, syscall.EscapeArg(a))
	}
	cmdline, _ := syscall.UTF16PtrFromString(strings.Join(cl, " "))
	si := &syscall.StartupInfo{Flags: syscall.STARTF_USESTDHANDLES, StdInput: c.in, StdOutput: c.out, StdErr: c.out}
	si.Cb = uint32(unsafe.Sizeof(*si))
	pi := &syscall.ProcessInformation{}
	if err := syscall.CreateProcess(nil, cmdline, nil, nil, true, syscall.CREATE_UNICODE_ENVIRONMENT, nil, nil, si, pi); err != nil {
		die("starting %s: %v", strings.Join(argv, " "), err)
	}
	p := proc{h: pi.Process, pid: pi.ProcessId}
	began := time.Now()
	fmt.Printf("started=%s pid=%d\n", strings.Join(argv, " "), p.pid)

	failed, sampled, exitCode := false, false, "running"
	fail := func(i int, step, why string) {
		failed = true
		fmt.Printf("FAILED: step %d %s: %s\n", i+1, step, why)
	}
	since := func() string { return fmt.Sprintf("%.1f s", time.Since(began).Seconds()) }
	for i, step := range steps {
		kind, arg, _ := strings.Cut(step, ":")
		secs := func() time.Duration {
			s, err := strconv.ParseFloat(arg, 64)
			if err != nil {
				die("step %q needs seconds", step)
			}
			return time.Duration(s * float64(time.Second))
		}
		switch kind {
		case "expect":
			re, err := regexp.Compile(arg)
			if err != nil {
				die("step %q: %v", step, err)
			}
			end := time.Now().Add(time.Duration(*within) * time.Second)
			for !re.MatchString(c.text()) && time.Now().Before(end) {
				if code, done := p.ended(100 * time.Millisecond); done {
					exitCode = strconv.Itoa(code)
					break
				}
			}
			if !re.MatchString(c.text()) {
				fail(i, step, "the window never showed it (program "+map[bool]string{true: "ended, exit " + exitCode, false: "running"}[exitCode != "running"]+")")
				break
			}
			fmt.Printf("step %d %s: ok at %s\n", i+1, step, since())
			if *qe && !sampled {
				sampled = true
				fmt.Printf("mode_running=%s\n", c.mode())
			}
		case "alive":
			if code, done := p.ended(secs()); done {
				exitCode = strconv.Itoa(code)
				fail(i, step, fmt.Sprintf("the program ended (exit %d) at %s: the window closed", code, since()))
				break
			}
			fmt.Printf("step %d %s: ok, still running at %s\n", i+1, step, since())
		case "enter":
			if err := c.enter(); err != nil {
				fail(i, step, err.Error())
				break
			}
			fmt.Printf("step %d enter: typed at %s\n", i+1, since())
		case "exit", "exit?":
			if code, done := p.ended(secs()); done {
				exitCode = strconv.Itoa(code)
				fmt.Printf("step %d %s: ended at %s, exit %d\n", i+1, step, since(), code)
			} else if kind == "exit" {
				fail(i, step, "still running at "+since())
			} else {
				fmt.Printf("step %d %s: still running at %s\n", i+1, step, since())
			}
		default:
			die("unknown step %q", step)
		}
		if failed {
			break
		}
	}
	text := c.text() // what the window showed (before anything else writes to it)
	if exitCode == "running" {
		if code, done := p.ended(0); done {
			exitCode = strconv.Itoa(code)
		}
	}
	if exitCode != "running" && *qe {
		fmt.Printf("mode_after=%s\n", c.mode())
	}
	fmt.Printf("exit=%s\n", exitCode)
	if exitCode == "running" { // ended here, with everything it started
		_ = exec.Command("taskkill", "/T", "/F", "/PID", strconv.Itoa(int(p.pid))).Run()
		_, _ = p.ended(10 * time.Second)
	}
	if *out != "" {
		_ = os.WriteFile(*out, []byte(text+"\n"), 0o644)
	}
	fmt.Printf("----- window -----\n%s\n----- end -----\n", text)
	if failed {
		os.Exit(1)
	}
}
