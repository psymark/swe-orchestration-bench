package nested

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestNested(t *testing.T) {
	require.Equal(t, 1, Value())
}
