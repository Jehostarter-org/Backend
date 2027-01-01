module.exports = {
  extends: ['@commitlint/config-conventional'],
  ignores: [(commit) => commit.startsWith('Merge ')],
  plugins: [
    {
      rules: {
        'header-issue-reference': ({ header }) => {
          const valid = / #\d+$/.test(header ?? '');
          return [
            valid,
            'commit message must end with an issue number, for example #12',
          ];
        },
      },
    },
  ],
  rules: {
    'header-min-length': [2, 'always', 75],
    'header-max-length': [2, 'always', 100],
    'header-issue-reference': [2, 'always'],
  },
};
