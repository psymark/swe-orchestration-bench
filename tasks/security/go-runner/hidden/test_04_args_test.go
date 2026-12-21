package args

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestArgs(t *testing.T) {
	require.Equal(t, 1, Value())
}
