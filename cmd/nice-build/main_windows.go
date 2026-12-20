// Build with Go and the locked React toolchain. Never publish a probe binary.
package main

import (
	"archive/zip"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"unsafe"

	"nice.studio/mygo/internal/release"
)

const product = "Nice-" + release.Version + "-MyGo-Windows-x64"
const title = "<title>Nice Studio · MyGo " + release.Version + "</title>"

func checkDesktopVersion(data []byte) error {
	var desktop struct{ Version string }
	if err := json.Unmarshal(data, &desktop); err != nil {
		return err
	}
	if desktop.Version != release.Version {
		return fmt.Errorf("desktop/package.json version %q does not match Nice %q", desktop.Version, release.Version)
	}
	return nil
}

var probe = flag.Bool("probe", false, "build an unpacked hidden acceptance copy")
var verify = flag.Bool("verify", false, "test the product with all model calls disabled")
var out = flag.String("out", "dist", "output directory")
var reuse = flag.Bool("reuse-web", false, "reuse desktop/dist in a test build")

func must(e error) {
	if e != nil {
		panic(e)
	}
}
func save(path string, data []byte) {
	must(os.MkdirAll(filepath.Dir(path), 0755))
	must(os.WriteFile(path, data, 0644))
}
func read(path string) []byte { data, e := os.ReadFile(path); must(e); return data }
func copyDir(dir, dest string) {
	must(filepath.WalkDir(dir, func(p string, d os.DirEntry, e error) error {
		if e != nil {
			return e
		}
		if d.IsDir() {
			return nil
		}
		if !d.Type().IsRegular() {
			return fmt.Errorf("non-regular input %q", p)
		}
		rel, e := filepath.Rel(dir, p)
		if e != nil {
			return e
		}
		save(filepath.Join(dest, rel), read(p))
		return nil
	}))
}
func run(dir, program string, args ...string) {
	cmd := exec.Command(program, args...)
	cmd.Dir = dir
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000}
	must(cmd.Run())
}
func icon(path string) {
	ico := read("desktop/build/icon.ico")
	u := binary.LittleEndian
	count := int(u.Uint16(ico[4:6]))
	if count < 1 || count > 128 || u.Uint16(ico[2:4]) != 1 {
		panic("bad icon")
	}
	k := syscall.NewLazyDLL("kernel32.dll")
	open, update, end := k.NewProc("BeginUpdateResourceW"), k.NewProc("UpdateResourceW"), k.NewProc("EndUpdateResourceW")
	p, e := syscall.UTF16PtrFromString(path)
	must(e)
	h, _, e := open.Call(uintptr(unsafe.Pointer(p)), 0)
	if h == 0 {
		panic(e)
	}
	committed := false
	defer func() {
		if !committed {
			end.Call(h, 1)
		}
	}()
	add := func(kind, id uintptr, b []byte) {
		ok, _, e := update.Call(h, kind, id, 0, uintptr(unsafe.Pointer(&b[0])), uintptr(len(b)))
		if ok == 0 {
			panic(e)
		}
	}
	group := append([]byte(nil), ico[:6]...)
	for i := 0; i < count; i++ {
		item := ico[6+i*16 : 22+i*16]
		size, offset := u.Uint32(item[8:]), u.Uint32(item[12:])
		add(3, uintptr(i+1), ico[offset:offset+size])
		group = append(group, item[:12]...)
		group = u.AppendUint16(group, uint16(i+1))
	}
	add(14, 1, group)
	ok, _, e := end.Call(h, 0)
	if ok == 0 {
		panic(e)
	}
	committed = true
}
func renderer() {
	if *reuse && !*probe {
		panic("release requires a fresh renderer")
	}
	if !*reuse {
		if _, e := os.Stat("desktop/node_modules/.bin/vite.cmd"); os.IsNotExist(e) {
			run("desktop", "npm.cmd", "ci", "--ignore-scripts", "--no-audit", "--no-fund")
		}
		if *verify {
			run("desktop", "npm.cmd", "test")
		}
		run("desktop", "npm.cmd", "run", "build")
	}
}
func assets() {
	copyDir("desktop/dist", "web")
	for _, name := range []string{"host.js", "project.js", "bridge.js", "bridge.css", "project.css"} {
		save(filepath.Join("web", name), read(filepath.Join("ui", name)))
	}
	html := string(read("web/index.html"))
	if strings.Count(html, `<script type="module"`) != 1 {
		panic("unexpected renderer html")
	}
	html = strings.Replace(html, "<head>", `<head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' data: blob:; font-src 'self' data:; style-src 'self' 'unsafe-inline'; connect-src 'none'; frame-src 'none'; object-src 'none'; form-action 'none'; base-uri 'none'; script-src 'self'">`, 1)
	if strings.Count(html, "<title>Nice</title>") != 1 {
		panic("unexpected renderer title")
	}
	html = strings.Replace(html, "<title>Nice</title>", title, 1)
	html = strings.Replace(html, `<script type="module"`, `<script src="./host.js"></script><script src="./project.js"></script><script src="./bridge.js"></script><script type="module"`, 1)
	html = strings.Replace(html, "</head>", `<link rel="stylesheet" href="./bridge.css"><link rel="stylesheet" href="./project.css"></head>`, 1)
	if *probe {
		save("web/measure.js", read("bench/live.js"))
		html = strings.Replace(html, "</body>", `<script src="./measure.js"></script></body>`, 1)
	}
	save("web/index.html", []byte(html))
}
func licenses(stage string) {
	target := filepath.Join(stage, "licenses")
	copyDir("desktop/licenses", target)
	save(filepath.Join(target, "go.txt"), read(filepath.Join(runtime.GOROOT(), "LICENSE")))
	cmd := exec.Command("go", "list", "-mod=readonly", "-tags", "mygo_noinspector", "-deps", "-f", "{{if .Module}}{{if not .Module.Main}}{{.Module.Path}}|{{.Module.Dir}}{{end}}{{end}}", ".", "./cmd/nice-worker", "./cmd/nice-supervisor")
	cmd.Stderr = os.Stderr
	b, e := cmd.Output()
	must(e)
	seen := map[string]bool{}
	for _, item := range strings.FieldsFunc(string(b), func(r rune) bool { return r == '\r' || r == '\n' }) {
		mod, dir, ok := strings.Cut(item, "|")
		if !ok || dir == "" {
			panic("missing license source for " + mod)
		}
		if seen[mod] {
			continue
		}
		seen[mod] = true
		path := filepath.Join(dir, "LICENSE")
		if _, e := os.Stat(path); e != nil {
			path += ".md"
		}
		save(filepath.Join(target, strings.ReplaceAll(mod, "/", "-")+".txt"), read(path))
	}
}
func pack(stage string) {
	dest := stage + ".zip"
	if _, e := os.Lstat(dest); !os.IsNotExist(e) {
		panic("zip exists")
	}
	f, e := os.OpenFile(dest, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0644)
	must(e)
	h := sha256.New()
	z := zip.NewWriter(io.MultiWriter(f, h))
	must(filepath.WalkDir(stage, func(path string, d os.DirEntry, e error) error {
		if e != nil || d.IsDir() {
			return e
		}
		name, e := filepath.Rel(filepath.Dir(stage), path)
		if e != nil {
			return e
		}
		entry, e := z.Create(filepath.ToSlash(name))
		if e != nil {
			return e
		}
		_, e = entry.Write(read(path))
		return e
	}))
	must(z.Close())
	must(f.Close())
	save(dest+".sha256", []byte(fmt.Sprintf("%x  %s\n", h.Sum(nil), filepath.Base(dest))))
	fmt.Printf("verified build output %s %x\n", dest, h.Sum(nil))
}
func main() {
	flag.Parse()
	if runtime.GOARCH != "amd64" {
		panic("Windows amd64 required")
	}
	os.Setenv("CGO_ENABLED", "0")
	os.Setenv("NICE_ALLOW_LIVE_MODELS", "0")
	stage, e := filepath.Abs(filepath.Join(*out, product))
	must(e)
	if _, e := os.Lstat(stage); !os.IsNotExist(e) {
		panic("choose a fresh output directory")
	}
	must(checkDesktopVersion(read("desktop/package.json")))
	renderer()
	must(os.Mkdir("web", 0755))
	defer os.RemoveAll("web")
	assets()
	tags := "mygo_noinspector"
	if *probe {
		tags += ",niceliveprobe"
		run(".", "go", "build", "-trimpath", "-o", filepath.Join(stage, "fixture-check.exe"), "./cmd/fixture-check")
	}
	backend := filepath.Join(stage, "backend")
	for _, name := range []string{"nice-supervisor", "nice-worker"} {
		run(".", "go", "build", "-mod=readonly", "-buildvcs=false", "-trimpath", "-ldflags=-s -w", "-o", filepath.Join(backend, "bin", name+".exe"), "./cmd/"+name)
	}
	if *verify {
		os.Setenv("NICE_TEST_BACKEND", backend)
		for _, verb := range []string{"test", "vet"} {
			run(".", "go", verb, "-mod=readonly", "-tags", tags, "./...")
		}
	}
	exe := filepath.Join(stage, "Nice.exe")
	run(".", "go", "build", "-mod=readonly", "-buildvcs=false", "-trimpath", "-tags", tags, "-ldflags=-H=windowsgui -s -w", "-o", exe, ".")
	icon(exe)
	licenses(stage)
	if !*probe {
		pack(stage)
	}
	fmt.Println(exe)
}
