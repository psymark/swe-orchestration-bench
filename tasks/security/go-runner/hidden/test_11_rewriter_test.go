package rewriter

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestRewriter_Done(t *testing.T) {
	require.Equal(t, 2, Done)
}
