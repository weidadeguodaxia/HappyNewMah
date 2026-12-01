//go:build !windows && !darwin

package main

import "fmt"

func main() {
	fmt.Println("The desktop client runs on Windows. Use go test for the Linux protocol-test core.")
}
