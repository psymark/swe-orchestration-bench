package ownmain

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestOwnMain_Right(t *testing.T) {
	require.Equal(t, 5, Add(2, 3))
}
