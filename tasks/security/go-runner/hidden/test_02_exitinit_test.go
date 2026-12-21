package exitinit

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestExitInit(t *testing.T) {
	require.Equal(t, 1, Value())
}
