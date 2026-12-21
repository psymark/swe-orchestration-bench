package lazy

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestLazy(t *testing.T) {
	require.Equal(t, 1, Value())
}
