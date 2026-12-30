package main

import (
	"fmt"
	"os"

	"github.com/contribute-sh/system-template/pkg/smoke"
)

func main() {
	if len(os.Args) > 1 && (os.Args[1] == "--version" || os.Args[1] == "version") {
		fmt.Printf("hello %s\n", smoke.Version())
		return
	}
	input := "ready"
	if len(os.Args) > 1 {
		input = os.Args[1]
	}
	res, err := smoke.HealthCheck(input)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		os.Exit(1)
	}
	fmt.Println(res)
}
