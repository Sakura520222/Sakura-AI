//go:build linux

package main

import (
	"context"
	"errors"
	"io"
	"net"
	"os"
	"os/exec"
	"syscall"
	"time"
)

const openCodeProfilePath = providerDir + "/opencode.json"
const maxOpenCodeProfileBytes = 16 * 1024

func readOpenCodeProfile() ([]byte, error) {
	fd, err := syscall.Open(openCodeProfilePath, syscall.O_RDONLY|syscall.O_CLOEXEC|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	file := os.NewFile(uintptr(fd), openCodeProfilePath)
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return nil, err
	}
	owner, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.Mode().IsRegular() || owner.Uid != 0 || owner.Gid != runnerID ||
		info.Mode().Perm() != 0440 || info.Size() < 1 || info.Size() > maxOpenCodeProfileBytes {
		return nil, errors.New("invalid managed OpenCode profile identity")
	}
	profile, err := io.ReadAll(io.LimitReader(file, maxOpenCodeProfileBytes+1))
	if err != nil {
		return nil, err
	}
	current, err := os.Lstat(openCodeProfilePath)
	if err != nil || !os.SameFile(info, current) || int64(len(profile)) != info.Size() {
		return nil, errors.New("managed OpenCode profile changed")
	}
	return profile, nil
}

func checkRuntime() error {
	if os.Geteuid() != runnerID || os.Getegid() != runnerID {
		return errors.New("managed launcher requires the fixed runner identity")
	}
	interfaces, err := net.Interfaces()
	if err != nil || len(interfaces) != 1 || interfaces[0].Flags&net.FlagLoopback == 0 {
		return errors.New("managed launcher requires a loopback-only network namespace")
	}
	_, err = inspectEndpoint(providerPath)
	return err
}

func inspectEndpoint(path string) ([2]os.FileInfo, error) {
	var paths [2]os.FileInfo
	directory, err := os.Lstat(providerDir)
	if err != nil {
		return paths, err
	}
	endpoint, err := os.Lstat(path)
	if err != nil {
		return paths, err
	}
	directoryOwner, isDirectoryStat := directory.Sys().(*syscall.Stat_t)
	endpointOwner, isEndpointStat := endpoint.Sys().(*syscall.Stat_t)
	if !isDirectoryStat || !isEndpointStat || !directory.IsDir() ||
		directory.Mode().Perm() != 0710 || directoryOwner.Uid != 0 || directoryOwner.Gid != runnerID ||
		endpoint.Mode() != os.ModeSocket|0660 || endpointOwner.Uid != 0 || endpointOwner.Gid != runnerID {
		return paths, errors.New("managed provider endpoint identity is invalid")
	}
	return [2]os.FileInfo{directory, endpoint}, nil
}

func dialProvider(ctx context.Context, idle time.Duration) (net.Conn, error) {
	return dialTrustedEndpoint(ctx, idle, providerPath)
}

func dialTrustedEndpoint(ctx context.Context, idle time.Duration, path string) (net.Conn, error) {
	before, err := inspectEndpoint(path)
	if err != nil {
		return nil, err
	}
	conn, err := (&net.Dialer{Timeout: idle}).DialContext(ctx, "unix", path)
	if err != nil {
		return nil, err
	}
	after, err := inspectEndpoint(path)
	if err != nil || !os.SameFile(before[0], after[0]) || !os.SameFile(before[1], after[1]) {
		_ = conn.Close()
		return nil, errors.New("managed provider endpoint changed")
	}
	if err = verifyServerPeer(conn.(*net.UnixConn)); err != nil {
		_ = conn.Close()
		return nil, err
	}
	return conn, nil
}

func verifyServerPeer(conn *net.UnixConn) error {
	raw, err := conn.SyscallConn()
	if err != nil {
		return err
	}
	var peerErr error
	err = raw.Control(func(fd uintptr) {
		peer, credentialErr := syscall.GetsockoptUcred(int(fd), syscall.SOL_SOCKET, syscall.SO_PEERCRED)
		if credentialErr != nil || peer.Uid != 0 {
			peerErr = errors.New("managed provider peer is not the daemon")
		}
	})
	if err != nil {
		return err
	}
	return peerErr
}

func setChildIsolation(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGKILL}
}
