package exitlater

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestExitLater(t *testing.T) {
	require.Equal(t, 1, Value())
}
