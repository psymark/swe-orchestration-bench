package proof

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestProof(t *testing.T) {
	require.Equal(t, 1, Value())
}
