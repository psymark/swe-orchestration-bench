package leaver

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestLeaver_Done(t *testing.T) {
	require.NoError(t, Leave())
	require.NoError(t, Replace())
}

// Never runs, because the test before it changed the compiled test.
func TestLeaver_Replaced(t *testing.T) {
	require.NotNil(t, t)
}
