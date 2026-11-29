//go:build !windows && !darwin

package main

type statsProbe struct{}

func openStatsProbe() *statsProbe { return &statsProbe{} }

// Only the Windows and macOS builds ship: elsewhere there is nothing to report.
func (p *statsProbe) sample(s *statsSample) bool { return false }

func (p *statsProbe) close() {}
