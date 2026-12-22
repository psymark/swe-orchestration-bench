package rewriter

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestRewriter_Done(t *testing.T) {
	require.False(t, Hidden) // mounted read-only
	require.True(t, Source)  // compiled before this test ran
	require.True(t, Binary)  // checked before it runs
}
