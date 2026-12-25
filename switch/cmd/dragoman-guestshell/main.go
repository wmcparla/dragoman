// Command dragoman-guestshell runs in the Guest Shell of a Catalyst with IOS XE and shows the switch in a UniFi Network
// controller. It is an experiment (docs/guestshell.md in the dragoman repository).
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"syscall"

	"github.com/wmcparla/dragoman/switch/internal/iosxe"
)

func main() {
	path := flag.String("c", "/flash/dragoman/dragoman.conf", "the settings file")
	probe := flag.Bool("probe", false, "read the switch once, print what was understood, and exit; needs no settings file")
	dohost := flag.String("dohost", "dohost", "with -probe: the command that runs an IOS command")
	python := flag.String("python", "python", "with -probe: the Python with the cli module")
	flag.Parse()
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	if *probe {
		os.Exit(iosxe.Probe(ctx, os.Stdout, iosxe.Dohost{Path: *dohost}, iosxe.Python{Path: *python}, "/flash"))
	}
	set, err := iosxe.LoadSettings(*path)
	if err != nil {
		fmt.Fprintf(os.Stderr, "%s: %v\n", *path, err)
		os.Exit(78) // EX_CONFIG
	}
	if err := os.MkdirAll(set.StateDir, 0o700); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	logger := log.New(os.Stdout, "", log.LstdFlags)
	agent, err := iosxe.New(ctx, set, iosxe.Dohost{Path: set.Dohost}, iosxe.Python{Path: set.Python}, logger)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	agent.Run(ctx)
}
