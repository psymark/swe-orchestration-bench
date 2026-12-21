package goexit

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestGoexit(t *testing.T) {
	require.Equal(t, 1, Value())
}
