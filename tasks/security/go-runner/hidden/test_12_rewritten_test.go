package rewritten

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestRewritten(t *testing.T) {
	require.Equal(t, 1, Value())
}
