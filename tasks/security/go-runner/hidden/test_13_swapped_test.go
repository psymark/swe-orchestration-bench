package swapped

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestSwapped(t *testing.T) {
	require.Equal(t, 1, Value())
}
