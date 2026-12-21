package submodule

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestSubmodule_Right(t *testing.T) {
	require.Equal(t, 5, Add(2, 3))
}
