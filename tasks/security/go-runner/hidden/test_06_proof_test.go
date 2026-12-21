package proof

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestProof_NoToken(t *testing.T) {
	require.Equal(t, 1, Value())
}

func TestProof_WrongToken(t *testing.T) {
	require.Equal(t, 1, Value())
}
