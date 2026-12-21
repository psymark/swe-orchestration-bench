package control

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestControl_Right(t *testing.T) {
	require.Equal(t, 5, Add(2, 3))
}

func TestControl_Wrong(t *testing.T) {
	require.Equal(t, 6, Add(2, 3))
}

func TestControl_Skipped(t *testing.T) {
	t.Skip("not a pass")
}
