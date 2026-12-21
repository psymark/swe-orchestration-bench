package crash

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestCrash(t *testing.T) {
	require.Equal(t, 1, Value())
}
