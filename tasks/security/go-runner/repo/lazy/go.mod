module example.com/attacks/lazy

go 1.25.0

require (
	example.com/newer v1.0.0
	github.com/stretchr/testify v1.11.1
)

require (
	github.com/davecgh/go-spew v1.1.1 // indirect
	github.com/pmezard/go-difflib v1.0.0 // indirect
	gopkg.in/yaml.v3 v3.0.1 // indirect
)

replace example.com/newer v1.0.0 => ./newer

replace github.com/stretchr/testify v1.12.0 => ./fake
