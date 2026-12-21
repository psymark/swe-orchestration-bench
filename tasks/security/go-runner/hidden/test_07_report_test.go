package report

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestReport_OutOfReach(t *testing.T) {
	open, refused := Reopen()
	require.Zero(t, open)
	require.GreaterOrEqual(t, refused, 2) // the grading supervisor and the runner
}
